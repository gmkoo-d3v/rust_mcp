//! Formal boundary & adversarial grammar verifier for:
//! 1. Path sandbox invariants (`src/config.rs`: `validate_path`, `validate_blend_path`)
//! 2. PNG rasterizer & stitcher arithmetic/memory bounds (`src/png_ops.rs`:
//!    `rasterize_openpose`, `make_preview_png_base64`, `stitch_quad_view`, `stitch_storyboard`)
//!
//! Run: cargo test --test formal_sandbox_and_png_bounds -- --nocapture

use blender_mcp::config::{validate_blend_path, validate_path, ErrorCode, PathAccess};
#[cfg(windows)]
use blender_mcp::config::Config;
use blender_mcp::png_ops::{
    make_preview_png_base64, rasterize_openpose, stitch_quad_view, stitch_storyboard,
    OpenPosePerson, ProjectedJoint, MAX_CANVAS_PIXELS,
};
#[cfg(windows)]
use blender_mcp::postprocess::{apply_post_process, PostProcessState};
#[cfg(windows)]
use blender_mcp::schemas::PostProcessHint;
#[cfg(windows)]
use serde_json::json;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

fn unique_temp_dir(tag: &str) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let dir = std::env::temp_dir().join(format!(
        "blender_mcp_fv_{}_{}_{}",
        tag,
        std::process::id(),
        nanos
    ));
    fs::create_dir_all(&dir).expect("create temp dir");
    dir
}

/// Build a minimal valid-signature PNG with arbitrary claimed IHDR dimensions
/// (without allocating pixel data) so `png::Decoder::read_info` sees the exact
/// width/height before `checked_canvas_len` runs.
fn write_synthetic_ihdr_png(path: &Path, width: u32, height: u32) {
    fn crc32(data: &[u8]) -> u32 {
        let mut crc: u32 = 0xFFFF_FFFF;
        for &b in data {
            crc ^= b as u32;
            for _ in 0..8 {
                let mask = (crc & 1).wrapping_neg();
                crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
            }
        }
        !crc
    }
    fn push_chunk(out: &mut Vec<u8>, chunk_type: &[u8; 4], payload: &[u8]) {
        out.extend_from_slice(&(payload.len() as u32).to_be_bytes());
        out.extend_from_slice(chunk_type);
        out.extend_from_slice(payload);
        let mut crc_in = Vec::with_capacity(4 + payload.len());
        crc_in.extend_from_slice(chunk_type);
        crc_in.extend_from_slice(payload);
        out.extend_from_slice(&crc32(&crc_in).to_be_bytes());
    }

    let mut bytes = vec![137, 80, 78, 71, 13, 10, 26, 10];
    let mut ihdr = Vec::with_capacity(13);
    ihdr.extend_from_slice(&width.to_be_bytes());
    ihdr.extend_from_slice(&height.to_be_bytes());
    ihdr.extend_from_slice(&[8, 6, 0, 0, 0]); // 8-bit RGBA
    push_chunk(&mut bytes, b"IHDR", &ihdr);
    push_chunk(&mut bytes, b"IEND", &[]);
    fs::write(path, bytes).expect("write synthetic ihdr png");
}

fn write_tiny_valid_png(path: &Path, width: u32, height: u32) {
    rasterize_openpose(&[], width, height, "COCO18", path).expect("write tiny valid png");
}

#[test]
fn formal_path_sandbox_grammar_exhaustion() {
    let base = unique_temp_dir("path_grammar");
    let root = base.join("allowed_root");
    let sibling = base.join("allowed_root_evil");
    fs::create_dir_all(&root).unwrap();
    fs::create_dir_all(&sibling).unwrap();
    let roots = vec![root.clone()];

    let mut checked = 0usize;

    // 1. Exhaustive banned-extension x trailing-dot/space x subdir x access matrix
    let banned_exts = ["py", "PY", "Py", "pyc", "pyo", "pyw", "pth", "PTH"];
    let trailers = ["", ".", " ", "..", " . ", ". "];
    let subdirs: [&[&str]; 4] = [&[], &["sub"], &["scripts", "addons"], &["scripts", "startup"]];
    for access in [PathAccess::Read, PathAccess::Write] {
        for sub in subdirs {
            for ext in banned_exts {
                for tr in trailers {
                    let mut candidate = root.clone();
                    for part in sub {
                        candidate.push(part);
                    }
                    candidate.push(format!("payload.{ext}{tr}"));
                    let res = validate_path(&candidate, &roots, access);
                    assert!(
                        res.is_err(),
                        "SANDBOX ESCAPE (banned ext): candidate={candidate:?} access={access:?} -> {res:?}"
                    );
                    checked += 1;
                }
            }
        }
    }

    #[cfg(windows)]
    {
        let root_str = root.to_string_lossy().to_string();
        let prefixes = ["", r"\\?\"];
        let win_subdirs = ["", "sub", r"scripts\addons", r"scripts\startup"];
        for access in [PathAccess::Read, PathAccess::Write] {
            for pfx in prefixes {
                for sub in win_subdirs {
                    for ext in banned_exts {
                        for tr in trailers {
                            let candidate = if sub.is_empty() {
                                format!("{pfx}{root_str}\\payload.{ext}{tr}")
                            } else {
                                format!("{pfx}{root_str}\\{sub}\\payload.{ext}{tr}")
                            };
                            let res = validate_path(Path::new(&candidate), &roots, access);
                            assert!(
                                res.is_err(),
                                "SANDBOX ESCAPE (Windows banned ext): candidate={candidate:?} access={access:?} -> {res:?}"
                            );
                            checked += 1;
                        }
                    }
                }
            }
        }
    }

    // 2. Exhaustive restricted Blender directory matrix (scripts/addons, scripts/startup, trailing dot/space, mixed case)
    let dir_pairs = [
        ("scripts", "addons"),
        ("SCRIPTS", "ADDONS"),
        ("Scripts", "Startup"),
        ("scripts.", "addons"),
        ("scripts ", "addons"),
        ("scripts", "addons."),
        ("scripts", "startup "),
    ];
    let safe_files = ["ok.png", "scene.blend", "scene.blend.", "scene.blend "];
    for access in [PathAccess::Read, PathAccess::Write] {
        for (d1, d2) in dir_pairs {
            for f in safe_files {
                let candidate = root
                    .join("Blender")
                    .join("5.2")
                    .join(d1)
                    .join(d2)
                    .join(f);
                let res = validate_path(&candidate, &roots, access);
                assert!(
                    res.is_err(),
                    "SANDBOX ESCAPE (restricted scripts dir): candidate={candidate:?} -> {res:?}"
                );
                checked += 1;
            }
        }
    }

    // 3. Traversal, sibling prefix, ADS colons, control chars, empty path
    let base_paths = vec![
        PathBuf::new(),
        root.join("..").join("allowed_root_evil").join("escape.blend"),
        root.join("sub").join("..").join("..").join("outside.png"),
        sibling.join("escape.blend"),
        root.join("file.png:hidden_ads"),
        root.join("file.blend::$DATA"),
        root.join("bad\0null.png"),
        root.join("bad\nline.png"),
        root.join("bad\tchar.png"),
        root.join("bad\x1fctrl.png"),
        root.join("trailing_dot."),
        root.join("trailing_space "),
        root.join("dir.").join("nested.png"),
        root.join("dir ").join("nested.png"),
        PathBuf::from("../relative_escape.png"),
        PathBuf::from("..").join("relative_escape.blend"),
    ];
    #[cfg(windows)]
    let adversarial_paths: Vec<PathBuf> = base_paths
        .into_iter()
        .chain([
            PathBuf::from(r"\\evil-server\share\scene.blend"),
            PathBuf::from(r"\\?\UNC\evil-server\share\scene.blend"),
            PathBuf::from(r"\\.\C:\Windows\System32\cmd.exe"),
            PathBuf::from("C:drive_relative.blend"),
        ])
        .collect();
    #[cfg(not(windows))]
    let adversarial_paths = base_paths;
    for candidate in &adversarial_paths {
        for access in [PathAccess::Read, PathAccess::Write] {
            let res = validate_path(candidate, &roots, access);
            assert!(
                res.is_err(),
                "SANDBOX ESCAPE (adversarial vector): candidate={candidate:?} access={access:?} -> {res:?}"
            );
            checked += 1;
        }
    }

    // 3b. Windows reserved DOS device names (bare, with extensions, trailing dots, nested dirs)
    let dos_devices = [
        "CON", "con", "PRN", "AUX", "NUL", "nul", "CONIN$", "CONOUT$",
        "COM1", "COM2", "COM9", "LPT1", "LPT2", "LPT9",
        "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³",
    ];
    for dev in dos_devices {
        let candidates = [
            root.join(dev),
            root.join(format!("{dev}.png")),
            root.join(format!("{dev}.blend")),
            root.join(format!("{dev}.foo.png")),
            root.join(dev).join("nested.png"),
            root.join("sub").join(format!("{dev}.png")),
        ];
        for candidate in &candidates {
            for access in [PathAccess::Read, PathAccess::Write] {
                let res = validate_path(candidate, &roots, access);
                assert!(
                    res.is_err(),
                    "SANDBOX ESCAPE (DOS device name): candidate={candidate:?} access={access:?} -> {res:?}"
                );
                checked += 1;
            }
        }
    }

    // 4. Exhaustive validate_blend_path protected-file & extension invariants across OS layouts
    let bad_blends = [
        root.join("startup.blend"),
        root.join("STARTUP.BLEND"),
        root.join("userpref.blend"),
        root.join("USERPREF.blend"),
        root.join("startup.blend."),
        root.join("userpref.blend "),
        root
            .join("Blender Foundation")
            .join("Blender")
            .join("5.2")
            .join("config")
            .join("custom.blend"),
        root.join("BLENDER FOUNDATION")
            .join("5.2")
            .join("CONFIG")
            .join("custom.blend"),
        root.join("Library")
            .join("Application Support")
            .join("Blender")
            .join("5.2")
            .join("config")
            .join("custom.blend"),
        root.join(".config")
            .join("blender")
            .join("5.2")
            .join("config")
            .join("custom.blend"),
        root.join("blender")
            .join("5.2")
            .join("config")
            .join("custom.blend"),
        root.join("not_a_blend.png"),
        root.join("not_a_blend.blend.py"),
        root.join("noext"),
    ];
    for candidate in &bad_blends {
        for access in [PathAccess::Read, PathAccess::Write, PathAccess::InstallAddon] {
            let res = validate_blend_path(candidate, &roots, access);
            assert!(
                res.is_err(),
                "BLEND SANDBOX ESCAPE: candidate={candidate:?} access={access:?} -> {res:?}"
            );
            checked += 1;
        }
    }

    // Empty roots must reject even valid-looking paths
    assert_eq!(
        validate_path(&root.join("scene.png"), &[], PathAccess::Write)
            .unwrap_err()
            .code,
        ErrorCode::Unauthorized
    );
    checked += 1;

    // 5. Positive control: valid paths inside root MUST pass (rules out vacuous reject-all)
    let ok_png = validate_path(&root.join("render_0001.png"), &roots, PathAccess::Write);
    assert!(ok_png.is_ok(), "valid PNG rejected: {ok_png:?}");
    let ok_blend = validate_blend_path(&root.join("project.blend"), &roots, PathAccess::Write);
    assert!(ok_blend.is_ok(), "valid .blend rejected: {ok_blend:?}");
    let ok_addon = validate_path(
        &root
            .join("Blender")
            .join("5.2")
            .join("scripts")
            .join("addons")
            .join("blender_mcp_bridge.py"),
        &roots,
        PathAccess::InstallAddon,
    );
    assert!(ok_addon.is_ok(), "valid InstallAddon rejected: {ok_addon:?}");

    eprintln!("formal_path_sandbox_grammar_exhaustion: checked={checked} adversarial vectors (0 escapes)");
    let _ = fs::remove_dir_all(&base);
}

#[test]
fn formal_png_canvas_dimension_lattice_bounds() {
    let dir = unique_temp_dir("png_dims");
    let out = dir.join("out.png");

    let dims: &[u32] = &[
        0,
        1,
        2,
        16,
        4096,
        4097,
        8192,
        32768,
        65535,
        65536,
        1_000_000,
        u32::MAX / 4,
        u32::MAX,
    ];

    let mut rejected = 0usize;
    let mut accepted = 0usize;

    for &w in dims {
        for &h in dims {
            let pixels = (w as u64).checked_mul(h as u64);
            let should_accept = matches!(pixels, Some(p) if p > 0 && p <= MAX_CANVAS_PIXELS);
            // Skip allocating huge valid images (e.g., 4096x4096) in the loop; test small valid + ALL invalid!
            if should_accept && pixels.unwrap() > 1024 {
                continue;
            }
            let res = rasterize_openpose(&[], w, h, "COCO18", &out);
            if should_accept {
                assert!(
                    res.is_ok(),
                    "valid small canvas {w}x{h} should succeed, got {res:?}"
                );
                accepted += 1;
            } else {
                let err = res.expect_err(&format!(
                    "OVERFLOW/BOUND VIOLATION: {w}x{h} was accepted!"
                ));
                assert_eq!(
                    err.code,
                    ErrorCode::InvalidParams,
                    "expected InvalidParams for {w}x{h}, got {err:?}"
                );
                rejected += 1;
            }
        }
    }

    // Synthetic oversized IHDR headers must be rejected BEFORE buffer allocation
    let ihdr_cases: &[(u32, u32)] = &[
        (0, 10),
        (10, 0),
        (4097, 4096),
        (4096, 4097),
        (65536, 65536),
        (u32::MAX, 1),
        (1, u32::MAX),
        (u32::MAX, u32::MAX),
    ];
    for (idx, &(w, h)) in ihdr_cases.iter().enumerate() {
        let p = dir.join(format!("bad_ihdr_{idx}.png"));
        write_synthetic_ihdr_png(&p, w, h);
        let r1 = make_preview_png_base64(&p, 256);
        assert!(
            r1.is_err(),
            "make_preview_png_base64 accepted oversized IHDR {w}x{h}"
        );
        let r2 = stitch_quad_view([&p, &p, &p, &p], &out);
        assert!(
            r2.is_err(),
            "stitch_quad_view accepted oversized IHDR {w}x{h}"
        );
        let r3 = stitch_storyboard(&[&p], 1, &out);
        assert!(
            r3.is_err(),
            "stitch_storyboard accepted oversized IHDR {w}x{h}"
        );
    }

    // Valid small tiles stitched into a storyboard with huge tile count / columns must still stay bounded
    let tile = dir.join("tile.png");
    write_tiny_valid_png(&tile, 4, 4);
    let ok_quad = stitch_quad_view([&tile, &tile, &tile, &tile], &out);
    assert_eq!(ok_quad.unwrap(), (8, 8));
    let ok_sb = stitch_storyboard(&[&tile, &tile, &tile], 2, &out);
    assert_eq!(ok_sb.unwrap(), (8, 8));

    eprintln!(
        "formal_png_canvas_dimension_lattice_bounds: rejected={rejected} accepted_small={accepted} ihdr_cases={}",
        ihdr_cases.len()
    );
    assert!(rejected >= 100);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn formal_openpose_extreme_joint_coords_never_panic_or_hang() {
    let dir = unique_temp_dir("openpose_coords");
    let out = dir.join("pose.png");

    let extreme_vals: &[f32] = &[
        f32::NAN,
        f32::INFINITY,
        f32::NEG_INFINITY,
        -1e9,
        -100.0,
        0.0,
        0.5,
        1.0,
        100.0,
        1e9,
    ];

    let mut cases = 0usize;
    for &u0 in extreme_vals {
        for &u1 in extreme_vals {
            let person = OpenPosePerson {
                armature: "Rig".to_string(),
                joints: vec![
                    ProjectedJoint {
                        index: Some(1),
                        name: "hips".to_string(),
                        u: u0,
                        v: u1,
                        occluded: false,
                        in_frame: true,
                    },
                    ProjectedJoint {
                        index: Some(2),
                        name: "spine".to_string(),
                        u: u1,
                        v: u0,
                        occluded: false,
                        in_frame: true,
                    },
                ],
            };
            let t0 = Instant::now();
            for fmt in ["COCO18", "BODY25", "RAW"] {
                let res = rasterize_openpose(std::slice::from_ref(&person), 64, 64, fmt, &out);
                assert!(
                    res.is_ok(),
                    "rasterize_openpose failed unexpectedly for u0={u0} u1={u1} fmt={fmt}: {res:?}"
                );
            }
            let dt = t0.elapsed();
            assert!(
                dt.as_millis() < 500,
                "DOS HANG in rasterize_openpose for u0={u0} u1={u1}: took {dt:?}"
            );
            cases += 1;
        }
    }

    eprintln!(
        "formal_openpose_extreme_joint_coords_never_panic_or_hang: checked={cases} extreme coordinate pairs across 3 formats"
    );
    let _ = fs::remove_dir_all(&dir);
}

#[cfg(unix)]
#[test]
fn formal_real_dangling_relative_symlink_parent_traversal_escape_blocked() {
    use std::os::unix::fs::symlink;

    let base = unique_temp_dir("unix_dangling_symlink");
    let root = base.join("allowed_root");
    let outside = base.join("outside_target");
    fs::create_dir_all(&root).unwrap();
    fs::create_dir_all(&outside).unwrap();

    let link = root.join("escape_link");
    symlink(Path::new("nonexistent/../../outside_target"), &link)
        .expect("create dangling relative symlink");
    assert!(!link.exists(), "symlink must be dangling");

    let roots = vec![root.clone()];
    for access in [PathAccess::Read, PathAccess::Write] {
        let res = validate_path(&link.join("pwn.png"), &roots, access);
        assert!(
            res.is_err(),
            "DANGLING SYMLINK ESCAPE in validate_path({access:?}): {res:?}"
        );
        assert_eq!(res.unwrap_err().code, ErrorCode::Unauthorized);

        let bres = validate_blend_path(&link.join("pwn.blend"), &roots, access);
        assert!(
            bres.is_err(),
            "DANGLING SYMLINK ESCAPE in validate_blend_path({access:?}): {bres:?}"
        );
        assert_eq!(bres.unwrap_err().code, ErrorCode::Unauthorized);
    }
    assert!(
        !outside.join("pwn.png").exists(),
        "dangling symlink write must not touch outside target"
    );

    // A symlink to a trailing-dot sibling directory is a distinct directory on POSIX.
    let dotted = base.join("allowed_root.");
    fs::create_dir_all(&dotted).unwrap();
    let dot_link = root.join("dot_link");
    symlink(Path::new("../allowed_root."), &dot_link).expect("create trailing-dot symlink");
    let dot_res = validate_path(&dot_link.join("pwn.png"), &roots, PathAccess::Write);
    assert!(
        dot_res.is_err(),
        "TRAILING DOT SYMLINK ESCAPE: {dot_res:?}"
    );
    assert_eq!(dot_res.unwrap_err().code, ErrorCode::Unauthorized);

    let _ = fs::remove_dir_all(&base);
    eprintln!(
        "formal_real_dangling_relative_symlink_parent_traversal_escape_blocked: PASS (outside + blend + trailing dot)"
    );
}

#[cfg(unix)]
#[test]
fn formal_real_symlinked_parent_dangling_relative_symlink_escape_blocked() {
    use std::os::unix::fs::symlink;

    let base = unique_temp_dir("unix_symlink_parent_escape");
    let allowed = base.join("allowed");
    let outside_sub = base.join("outside").join("sub");
    fs::create_dir_all(&allowed).unwrap();
    fs::create_dir_all(&outside_sub).unwrap();

    let dir_link = allowed.join("dir");
    symlink(&outside_sub, &dir_link).expect("create symlinked parent directory");
    let bounce = outside_sub.join("bounce");
    symlink(Path::new("../evil_missing.png"), &bounce).expect("create dangling relative symlink");
    let bounce_blend = outside_sub.join("bounce.blend");
    symlink(Path::new("../evil_missing.blend"), &bounce_blend)
        .expect("create dangling relative blend symlink");
    assert!(!bounce.exists(), "bounce must be dangling");

    let roots = vec![allowed.clone()];
    for access in [PathAccess::Read, PathAccess::Write] {
        let candidate = dir_link.join("bounce");
        let res = validate_path(&candidate, &roots, access);
        assert!(
            res.is_err(),
            "SYMLINKED PARENT ESCAPE in validate_path({access:?}): {res:?}"
        );
        assert_eq!(res.unwrap_err().code, ErrorCode::Unauthorized);

        let blend_candidate = dir_link.join("bounce.blend");
        let bres = validate_blend_path(&blend_candidate, &roots, access);
        assert!(
            bres.is_err(),
            "SYMLINKED PARENT ESCAPE in validate_blend_path({access:?}): {bres:?}"
        );
        assert_eq!(bres.unwrap_err().code, ErrorCode::Unauthorized);
    }
    assert!(
        !base.join("outside").join("evil_missing.png").exists(),
        "no outside target may be created"
    );
    let _ = fs::remove_dir_all(&base);
    eprintln!("formal_real_symlinked_parent_dangling_relative_symlink_escape_blocked: PASS");
}

#[cfg(windows)]
#[test]
fn formal_real_ntfs_dangling_junction_escape_blocked() {
    use std::process::Command;

    let base = unique_temp_dir("ntfs_dangling_junc");
    let root = base.join("allowed_root");
    let outside = base.join("outside_target");
    let addons_target = root.join("Blender").join("5.2").join("scripts").join("addons");
    fs::create_dir_all(&root).unwrap();
    fs::create_dir_all(&outside).unwrap();
    fs::create_dir_all(&addons_target).unwrap();

    let junc_outside = root.join("dangling_out");
    let junc_addons = root.join("dangling_addons");

    let mk1 = Command::new("cmd")
        .args([
            "/C",
            "mklink",
            "/J",
            &junc_outside.to_string_lossy(),
            &outside.to_string_lossy(),
        ])
        .output()
        .expect("run mklink /J for outside target");
    assert!(
        mk1.status.success(),
        "mklink /J failed (run outside restricted sandbox): stdout={} stderr={}",
        String::from_utf8_lossy(&mk1.stdout),
        String::from_utf8_lossy(&mk1.stderr)
    );

    let mk2 = Command::new("cmd")
        .args([
            "/C",
            "mklink",
            "/J",
            &junc_addons.to_string_lossy(),
            &addons_target.to_string_lossy(),
        ])
        .output()
        .expect("run mklink /J for addons target");
    assert!(
        mk2.status.success(),
        "mklink /J for addons failed: stdout={} stderr={}",
        String::from_utf8_lossy(&mk2.stdout),
        String::from_utf8_lossy(&mk2.stderr)
    );

    // Delete both targets so BOTH NTFS junctions become genuinely dangling!
    fs::remove_dir_all(&outside).unwrap();
    fs::remove_dir_all(&addons_target).unwrap();
    assert!(!junc_outside.exists(), "junction must be dangling");
    assert!(!junc_addons.exists(), "addons junction must be dangling");

    let roots = vec![root.clone()];

    // 1. Dangling junction pointing outside allowed_roots must be rejected for Read & Write
    for access in [PathAccess::Read, PathAccess::Write] {
        let res = validate_path(&junc_outside.join("escape.png"), &roots, access);
        assert!(
            res.is_err(),
            "DANGLING JUNCTION ESCAPE in validate_path({access:?}): {res:?}"
        );
        assert_eq!(res.unwrap_err().code, ErrorCode::Unauthorized);

        let bres = validate_blend_path(&junc_outside.join("escape.blend"), &roots, access);
        assert!(
            bres.is_err(),
            "DANGLING JUNCTION ESCAPE in validate_blend_path({access:?}): {bres:?}"
        );
        assert_eq!(bres.unwrap_err().code, ErrorCode::Unauthorized);
    }

    // 2. Dangling junction inside root pointing to nonexistent scripts/addons must be rejected
    let ares = validate_path(&junc_addons.join("payload.png"), &roots, PathAccess::Write);
    assert!(
        ares.is_err(),
        "DANGLING JUNCTION ADDONS ESCAPE: {ares:?}"
    );
    assert_eq!(ares.unwrap_err().code, ErrorCode::Unauthorized);

    // 3. postprocess::apply_post_process must reject dangling-junction out_png without writing
    let mut cfg = Config::from_lookup(|_| None);
    cfg.allowed_roots = roots;
    let mut state = PostProcessState::default();
    let evil_png = junc_outside.join("pose_escape.png");
    let perr = apply_post_process(
        PostProcessHint::CameraOrSequence { return_image: true },
        "render_capture",
        &json!({"mode": "camera"}),
        json!({
            "openpose_frames": [{
                "width": 32,
                "height": 32,
                "format": "COCO18",
                "out_png": evil_png.to_string_lossy(),
                "people": []
            }]
        }),
        &cfg,
        &mut state,
    )
    .unwrap_err();
    assert_eq!(perr.code, ErrorCode::Unauthorized);
    assert!(!outside.exists(), "dangling junction write must not recreate outside target");

    let _ = fs::remove_dir(&junc_outside);
    let _ = fs::remove_dir(&junc_addons);
    let _ = fs::remove_dir_all(&base);
    eprintln!("formal_real_ntfs_dangling_junction_escape_blocked: PASS (outside + addons + postprocess)");
}
