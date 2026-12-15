//! Static responses. Resolve paths and inspect metadata on the same open file.
mod encode;

use std::{
    fs::{File, Metadata},
    io,
    os::unix::fs::{FileExt, MetadataExt},
    path::{Path, PathBuf},
    sync::Arc,
    time::{Duration, UNIX_EPOCH},
};

use bytes::Bytes;
use futures_util::stream;
use http::{HeaderMap, Method, Response, header::*, request::Parts};
use http_body_util::{BodyExt, StreamBody};
use httpdate::{fmt_http_date, parse_http_date};
use hyper::body::Frame;
use rustix::fs::{self, Mode, OFlags};
use serde::Deserialize;

use crate::{Body, BoxError, reply};
pub use encode::compress;
use encode::{Coding, Preferences};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    root: PathBuf,
    index: Option<String>,
    #[serde(default)]
    try_files: Vec<String>,
    #[serde(default)]
    pub canonical_uris: bool,
}

pub struct Files {
    root: PathBuf,
    directory: Arc<Directory>,
}

struct Directory {
    fd: File,
    index: String,
    fallbacks: Vec<String>,
    canonical_uris: bool,
}

impl Config {
    pub fn prepare(self, base: &Path) -> Result<Files, String> {
        if self.root.as_os_str().is_empty() {
            return Err("files.root must name a directory, e.g. './public'".into());
        }
        let index = self.index.unwrap_or_else(|| "index.html".into());
        if !safe_segment(&index) || index.contains('/') {
            return Err("files.index must be a single filename, e.g. 'index.html'".into());
        }
        if self.try_files.len() > 16 || self.try_files.iter().any(|p| !safe_path(p)) {
            return Err(
                "files.try_files expects up to 16 absolute URL paths, e.g. ['/index.html']".into(),
            );
        }
        let root = base
            .join(self.root)
            .canonicalize()
            .map_err(|_| "files.root must exist, e.g. './public'")?;
        let fd = fs::open(
            &root,
            OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC | OFlags::NOFOLLOW,
            Mode::empty(),
        )
        .map_err(|_| "files.root must be a readable directory, e.g. './public'")?;
        Ok(Files {
            root,
            directory: Arc::new(Directory {
                fd: fd.into(),
                index,
                fallbacks: self.try_files,
                canonical_uris: self.canonical_uris,
            }),
        })
    }
}

fn safe_segment(s: &str) -> bool {
    !matches!(s, "" | "." | ".." | ".kubio")
        && !s.contains('\\')
        && !s.chars().any(char::is_control)
}

fn safe_path(path: &str) -> bool {
    path.strip_prefix('/')
        .is_some_and(|p| p.split_terminator('/').all(safe_segment))
}

fn decode_path(path: &str) -> Option<String> {
    let decoded = crate::route::safe_path(path)?;
    safe_path(&decoded).then(|| decoded.into_owned())
}

fn open_beneath(dir: &File, path: &str) -> io::Result<File> {
    let flags = OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NONBLOCK | OFlags::NOFOLLOW;
    #[cfg(target_os = "linux")]
    {
        // A name-based canonicalize-then-open check would race renames.
        use rustix::fs::ResolveFlags;
        let resolve = ResolveFlags::BENEATH | ResolveFlags::NO_SYMLINKS;
        Ok(fs::openat2(dir, path, flags, Mode::empty(), resolve)?.into())
    }
    #[cfg(not(target_os = "linux"))]
    {
        let mut file = dir.try_clone()?;
        for part in path.split_terminator('/') {
            file = fs::openat(file, part, flags, Mode::empty())?.into();
        }
        Ok(file)
    }
}

struct Asset {
    file: File,
    meta: Metadata,
    mime: &'static str,
    coding: Option<Coding>,
    dynamic: bool,
    directory_index: bool,
}

impl Directory {
    fn lookup(&self, path: &str, prefs: Preferences) -> Result<Asset, u16> {
        for (i, candidate) in std::iter::once(path)
            .chain(self.fallbacks.iter().map(String::as_str))
            .enumerate()
        {
            let direct = self.canonical_uris && i == 0;
            let relative = &candidate[1..];
            let lookup = if direct {
                relative.trim_end_matches('/')
            } else {
                relative
            };
            match self.asset(lookup, prefs) {
                Ok(file) => {
                    if direct && file.directory_index != path.ends_with('/') {
                        return Err(308);
                    }
                    return Ok(file);
                }
                Err(e) => match e.kind() {
                    io::ErrorKind::NotFound | io::ErrorKind::NotADirectory => continue,
                    io::ErrorKind::PermissionDenied => return Err(403),
                    _ if e.raw_os_error() == Some(rustix::io::Errno::LOOP.raw_os_error()) => {
                        return Err(404);
                    }
                    _ => return Err(500),
                },
            }
        }
        Err(404)
    }

    fn asset(&self, path: &str, prefs: Preferences) -> io::Result<Asset> {
        let mut file = open_beneath(&self.fd, if path.is_empty() { "." } else { path })?;
        let mut meta = file.metadata()?;
        let index;
        let directory_index = meta.is_dir();
        let path = if directory_index {
            file = open_beneath(&file, &self.index)?;
            meta = file.metadata()?;
            index = if path.is_empty() {
                self.index.clone()
            } else {
                format!("{}/{}", path.trim_end_matches('/'), self.index)
            };
            &index
        } else {
            path
        };
        if !meta.is_file() {
            return Err(io::ErrorKind::NotFound.into());
        }
        let mime = mime_guess::from_path(path)
            .first_raw()
            .unwrap_or("application/octet-stream");
        let mut asset = Asset {
            file,
            meta,
            mime,
            coding: None,
            dynamic: false,
            directory_index,
        };
        if let Some(coding) = prefs.preferred {
            let sidecar = format!("{path}.{}", coding.extension());
            if let Ok(file) = open_beneath(&self.fd, &sidecar) {
                let meta = file.metadata()?;
                if meta.is_file() && meta.modified()? >= asset.meta.modified()? {
                    return Ok(Asset {
                        file,
                        meta,
                        mime,
                        coding: Some(coding),
                        dynamic: false,
                        directory_index,
                    });
                }
            }
            if encode::eligible(mime, Some(asset.meta.len()), prefs.identity) {
                asset.coding = Some(coding);
                asset.dynamic = true;
            }
        }
        Ok(asset)
    }
}

impl Files {
    pub fn root(&self) -> &Path {
        &self.root
    }

    pub async fn serve(&self, req: &Parts, compress: bool) -> Response<Body> {
        if !matches!(req.method, Method::GET | Method::HEAD) {
            let mut res = reply(405, "");
            res.headers_mut()
                .insert(ALLOW, HeaderValue::from_static("GET, HEAD"));
            return res;
        }
        let Some(path) = decode_path(req.uri.path()) else {
            return reply(404, "");
        };
        let mut prefs = Preferences::parse(&req.headers, compress);
        if prefs.identity && req.method == Method::GET && req.headers.contains_key(RANGE) {
            prefs.preferred = None;
        }
        // Unconditional small GETs need only one blocking pool round trip.
        // HEAD, ranges and validators still decide what to read after lookup.
        let prefetch = req.method == Method::GET
            && ![
                RANGE,
                IF_MATCH,
                IF_NONE_MATCH,
                IF_MODIFIED_SINCE,
                IF_UNMODIFIED_SINCE,
            ]
            .iter()
            .any(|key| req.headers.contains_key(key));
        let dir = Arc::clone(&self.directory);
        let lookup = tokio::task::spawn_blocking(move || {
            let asset = dir.lookup(&path, prefs)?;
            let size = asset.meta.len();
            let bytes = if prefetch && (1..=16 * 1024).contains(&size) && !asset.dynamic {
                let mut buf = vec![0; size as usize];
                asset.file.read_exact_at(&mut buf, 0).map_err(|_| 500u16)?;
                Some(Bytes::from(buf))
            } else {
                None
            };
            Ok::<_, u16>((asset, bytes))
        });
        let (asset, bytes) = match lookup.await {
            Ok(Ok(result)) => result,
            Ok(Err(308)) => {
                // Original validated bytes only. No decoded path or fallback leaks into Location.
                let path = req.uri.path();
                let mut location = path
                    .strip_suffix('/')
                    .map(str::to_owned)
                    .unwrap_or_else(|| format!("{path}/"));
                if let Some(q) = req.uri.query() {
                    location.push('?');
                    location.push_str(q);
                }
                let Ok(value) = HeaderValue::try_from(location) else {
                    return reply(400, "");
                };
                let mut res = reply(308, "");
                res.headers_mut().insert(LOCATION, value);
                return res;
            }
            Ok(Err(status)) => return reply(status, ""),
            Err(_) => return reply(500, ""),
        };
        if asset.coding.is_none() && !prefs.identity {
            return encode::not_acceptable();
        }
        asset.respond(req, compress, bytes)
    }
}

impl Asset {
    fn respond(self, req: &Parts, compress: bool, prefetched: Option<Bytes>) -> Response<Body> {
        let size = self.meta.len();
        let encoding = self.coding.map_or("identity", Coding::name);
        let weak = if self.dynamic { "W/" } else { "" };
        let etag = format!(
            "{weak}\"{:x}-{:x}-{:x}-{:x}-{size:x}-{encoding}\"",
            self.meta.dev(),
            self.meta.ino(),
            self.meta.ctime(),
            self.meta.ctime_nsec()
        );
        let modified = u64::try_from(self.meta.mtime())
            .ok()
            .filter(|secs| *secs < 253_402_300_800)
            .map(|secs| UNIX_EPOCH + Duration::from_secs(secs));
        let mut res = Response::builder().header(ETAG, &etag).header(
            ACCEPT_RANGES,
            if self.coding.is_none() {
                "bytes"
            } else {
                "none"
            },
        );
        if compress {
            res = res.header(VARY, "Accept-Encoding");
        }
        if let Some(time) = modified {
            res = res.header(LAST_MODIFIED, fmt_http_date(time));
        }
        let h = &req.headers;
        let failed = if h.contains_key(IF_MATCH) {
            !has_tag(h, IF_MATCH, &etag, false)
        } else {
            date(h, IF_UNMODIFIED_SINCE)
                .zip(modified)
                .is_some_and(|(d, m)| m > d)
        };
        if failed {
            return res.status(412).body(empty()).unwrap();
        }
        if let Some(coding) = self.coding {
            res = res.header(CONTENT_ENCODING, coding.name());
        }
        let cached = if h.contains_key(IF_NONE_MATCH) {
            has_tag(h, IF_NONE_MATCH, &etag, true)
        } else {
            date(h, IF_MODIFIED_SINCE)
                .zip(modified)
                .is_some_and(|(d, m)| m <= d)
        };
        if cached {
            return res.status(304).body(empty()).unwrap();
        }
        let mut offset = 0;
        let mut length = size;
        if req.method == Method::GET
            && self.coding.is_none()
            && h.get(IF_RANGE).is_none_or(|v| {
                v == etag.as_str() || date(h, IF_RANGE).zip(modified).is_some_and(|(d, m)| d == m)
            })
            && let Some(range) = h
                .get(RANGE)
                .and_then(|r| r.to_str().ok())
                .and_then(|r| byte_range(r, size))
        {
            let Ok((start, end)) = range else {
                return res
                    .status(416)
                    .header(CONTENT_RANGE, format!("bytes */{size}"))
                    .body(empty())
                    .unwrap();
            };
            offset = start;
            length = end - start + 1;
            res = res
                .status(206)
                .header(CONTENT_RANGE, format!("bytes {start}-{end}/{size}"));
        }
        res = if self.mime.starts_with("text/") {
            res.header(CONTENT_TYPE, format!("{}; charset=utf-8", self.mime))
        } else {
            res.header(CONTENT_TYPE, self.mime)
        };
        if !self.dynamic {
            res = res.header(CONTENT_LENGTH, length);
        }
        let body = if req.method == Method::HEAD || (length == 0 && !self.dynamic) {
            empty()
        } else if let Some(bytes) = prefetched {
            crate::full(bytes)
        } else {
            let body = read_file(self.file, offset, length);
            if self.dynamic {
                match encode::stream_body(body, self.coding.unwrap()) {
                    Some(body) => body,
                    None => return reply(503, ""),
                }
            } else {
                body
            }
        };
        res.body(body).unwrap()
    }
}

fn date(h: &HeaderMap, name: HeaderName) -> Option<std::time::SystemTime> {
    parse_http_date(h.get(name)?.to_str().ok()?).ok()
}

fn has_tag(h: &HeaderMap, name: HeaderName, tag: &str, weak: bool) -> bool {
    h.get_all(name)
        .iter()
        .filter_map(|s| s.to_str().ok())
        .flat_map(|s| s.split(','))
        .map(str::trim)
        .any(|v| {
            v == "*"
                || if weak {
                    v.trim_start_matches("W/") == tag.trim_start_matches("W/")
                } else {
                    !tag.starts_with("W/") && v == tag
                }
        })
}

// None means ignore the Range field. An unsatisfiable single range yields 416.
fn byte_range(value: &str, size: u64) -> Option<Result<(u64, u64), ()>> {
    let (unit, range) = value.split_once('=')?;
    if !unit.eq_ignore_ascii_case("bytes") || range.contains(',') {
        return None;
    }
    let (first, last) = range.split_once('-')?;
    let number = |n: &str| {
        (!n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
            .then(|| n.parse::<u64>().unwrap_or(u64::MAX))
    };
    let start = if first.is_empty() {
        size.saturating_sub(number(last)?)
    } else {
        number(first)?
    };
    if start >= size {
        return Some(Err(()));
    }
    let end = if first.is_empty() || last.is_empty() {
        size - 1
    } else {
        number(last)?.min(size - 1)
    };
    Some(if end >= start {
        Ok((start, end))
    } else {
        Err(())
    })
}

fn empty() -> Body {
    http_body_util::Empty::<Bytes>::new()
        .map_err(|e| match e {})
        .boxed_unsync()
}

fn read_file(file: File, start: u64, length: u64) -> Body {
    let chunks = stream::try_unfold((file, start, length), |(file, pos, remaining)| async move {
        if remaining == 0 {
            return Ok::<_, BoxError>(None);
        }
        let n = remaining.min(64 * 1024);
        let (file, bytes) = tokio::task::spawn_blocking(move || {
            let mut buf = vec![0; n as usize];
            file.read_exact_at(&mut buf, pos)?;
            Ok::<_, io::Error>((file, Bytes::from(buf)))
        })
        .await??;
        Ok(Some((Frame::data(bytes), (file, pos + n, remaining - n))))
    });
    StreamBody::new(chunks).boxed_unsync()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ranges() {
        assert_eq!(byte_range("bytes=1-3", 3), Some(Ok((1, 2))));
        assert_eq!(byte_range("bytes=-2", 3), Some(Ok((1, 2))));
        assert_eq!(byte_range("bytes=0-", 0), Some(Err(())));
        assert_eq!(byte_range("bytes=-0", 3), Some(Err(())));
        assert_eq!(
            byte_range("bytes=1844674407370955161600-", 3),
            Some(Err(()))
        );
        assert_eq!(byte_range("bytes=0-1,2-3", 3), None);
    }

    #[test]
    fn path_boundaries() {
        for raw in [
            "",
            "/..",
            "/%2e%2e",
            "/%2F",
            "/.kubio/a",
            "/%00",
            "/%5c",
            "//",
            "/%fg",
        ] {
            assert_eq!(decode_path(raw), None, "{raw}");
        }
        assert_eq!(
            decode_path("/sub/one%20two").as_deref(),
            Some("/sub/one two")
        );
        assert_eq!(decode_path("/").as_deref(), Some("/"));
    }
}
