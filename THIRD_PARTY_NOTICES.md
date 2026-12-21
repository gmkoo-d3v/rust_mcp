# Third-party notices — blender-mcp

## Vendored or copied source code

None. The Rust (`src/`, `tests/`) and Python (`python/`) source in this repository was written for this project; no third-party source files were copied into the repository.

## Rust dependencies (crates.io)

The binary is built with Cargo from the crates below. Exact resolved versions and checksums are pinned in `Cargo.lock`; the full license texts ship inside each crate package in Cargo's registry cache.

| Crate | Version | License |
|---|---|---|
| `adler2` | 2.0.1 | 0BSD OR MIT OR Apache-2.0 |
| `base64` | 0.22.1 | MIT OR Apache-2.0 |
| `bitflags` | 1.3.2 | MIT/Apache-2.0 |
| `cfg-if` | 1.0.5 | MIT OR Apache-2.0 |
| `crc32fast` | 1.5.6 | MIT OR Apache-2.0 |
| `fdeflate` | 0.3.7 | MIT OR Apache-2.0 |
| `flate2` | 1.1.11 | MIT OR Apache-2.0 |
| `itoa` | 1.0.19 | MIT OR Apache-2.0 |
| `memchr` | 2.8.4 | Unlicense OR MIT |
| `miniz_oxide` | 0.8.9 | MIT OR Zlib OR Apache-2.0 |
| `miniz_oxide` | 0.9.1 | MIT OR Zlib OR Apache-2.0 |
| `png` | 0.17.16 | MIT OR Apache-2.0 |
| `proc-macro2` | 1.0.107 | MIT OR Apache-2.0 |
| `quote` | 1.0.47 | MIT OR Apache-2.0 |
| `serde` | 1.0.230 | MIT OR Apache-2.0 |
| `serde_core` | 1.0.230 | MIT OR Apache-2.0 |
| `serde_derive` | 1.0.230 | MIT OR Apache-2.0 |
| `serde_json` | 1.0.157 | MIT OR Apache-2.0 |
| `simd-adler32` | 0.3.10 | MIT |
| `syn` | 3.0.10 | MIT OR Apache-2.0 |
| `unicode-ident` | 1.0.27 | (MIT OR Apache-2.0) AND Unicode-3.0 |
| `zlib-rs` | 0.6.9 | Zlib |
| `zmij` | 1.0.23 | MIT |

Direct dependencies declared in `Cargo.toml`: `serde`, `serde_json`, `base64`, `png`.

## External runtime tools (not bundled)

The project drives tools that are installed separately and are not distributed in this repository:

- Blender 5.2 LTS (GPL-3.0-or-later) — executable launched by the MCP server.
- FFmpeg (LGPL/GPL depending on build) — invoked by the VSE H.264 encode paths (`h264_nvenc`, `h264_videotoolbox`, `h264_vaapi`, `h264_amf`, `h264_qsv`, `libx264`) and verification scripts; installed separately, not bundled.
- Platform media runtimes — NVIDIA NVENC, Apple VideoToolbox, VA-API, AMD AMF, and Intel Quick Sync are used through FFmpeg when available for VSE H.264 encoding. None are bundled.

## Third-party code used by separate demo projects

The separate `../flag-three/` demo vendors three.js 0.187.0 (MIT). Its provenance, file hashes, and license text are recorded in `../flag-three/THIRD_PARTY_NOTICES.md` and `../flag-three/vendor/LICENSE-three.txt`; none of that code is included in this repository.
