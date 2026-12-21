---
name: concurrency-and-sandbox-fv
description: Runs code-linked formal verification over blender-mcp request cancellation ownership, BridgeClient desync recovery, Windows path sandbox rules, and PNG rasterizer arithmetic bounds. Use after editing src/dispatch.rs, src/bridge.rs, src/config.rs, or src/png_ops.rs.
---

# Concurrency, Sandbox, and PNG Bounds Formal Verification

Verified in sync with code commit: `7f422a7` (Stage 3A hardened Rust dispatch/bridge/sandbox/png_ops; Stage 2 initial verifier at `504e299`)

## Exact Rerun Command

```powershell
cargo test --test cancel_ownership_model --test formal_dispatch_transport_model --test formal_sandbox_and_png_bounds -- --nocapture
```

Expected passing output:
- `cancel_ownership_model`: 5 passed (5,560 complete request interleavings)
- `formal_dispatch_transport_model`: 2 passed (249 coupled BFS states, 834 transitions, 94 desync states, 110 recoveries + live loopback `BridgeClient` protocol proof)
- `formal_sandbox_and_png_bounds`: 4 passed (1,138 adversarial path vectors including Windows DOS device names with 0 escapes, real NTFS dangling junction escape proof across `validate_path`/`validate_blend_path`/`postprocess`, 117 invalid canvas dimension pairs + 8 oversized IHDR headers rejected, 100 extreme OpenPose coordinate pairs across 3 formats with 0 panics or hangs)

## Properties Checked

1. **Single-Worker Mutual Exclusion and Cancel Ownership (`cancel_ownership_model`, `formal_dispatch_transport_model`)**
   - Guarantees at most one request executes at a time, a queued cancel skips execution without touching the bridge, an in-flight cancel emits `FinishAction::CancelJob` at most once and only for the matching owner and non-empty running `job_id`, and all internal tracker sets are empty once requests finish.
   - If violated: a cancelled request can kill another request's render job, run after cancellation, or leak request IDs and poison future reused IDs.

2. **BridgeClient Desync Barrier and Probe Liveness (`formal_dispatch_transport_model`)**
   - Guarantees a non-probe sync timeout latches `BridgeClient::is_desynced() == true`, blocks every subsequent non-probe command (including `render_capture {mode: "camera"}`) with `BUSY_DESYNC` without transmitting it while `active_sync_cmd` is non-null, keeps probe commands (`hello`, `ping`, `status`, `shutdown`, and `render_capture` with `mode` in `job_status`/`job_cancel`/`job_force_release`) live over `127.0.0.1` and `localhost` and incapable of latching desync on timeout, and restores normal execution once `status` reports `active_sync_cmd == null`.
   - If violated: a second write/render command interleaves on Blender's main thread after a timeout, or recovery probes deadlock behind the desync barrier.

3. **Windows Path Sandbox Exhaustion (`formal_sandbox_and_png_bounds`)**
   - Guarantees `validate_path` and `validate_blend_path` reject banned Python extensions (`.py`, `.pyc`, `.pyo`, `.pyw`, `.pth`), restricted Blender directories (`scripts/addons`, `scripts/startup`, `Blender Foundation/.../config`), protected files (`startup.blend`, `userpref.blend`), `..` traversal, sibling-prefix roots, UNC and device prefixes, NTFS ADS colons, control characters, Windows trailing dot/space smuggling, Windows reserved DOS device names (`CON`, `PRN`, `AUX`, `NUL`, `CONIN$`, `CONOUT$`, `COM1`–`COM9`, `LPT1`–`LPT9`, superscripts), dangling symlinks/junctions, drive-relative paths, and empty roots, while accepting valid paths inside configured roots.
   - If violated: an MCP client can overwrite Blender startup/addon scripts, write outside `BLENDER_MCP_ROOTS`, or smuggle `.py` files through Windows trailing-dot normalization.

4. **PNG Rasterizer and Stitcher Memory/Arithmetic Safety (`formal_sandbox_and_png_bounds`)**
   - Guarantees `rasterize_openpose`, `make_preview_png_base64`, `stitch_quad_view`, and `stitch_storyboard` enforce `0 < width * height <= MAX_CANVAS_PIXELS` before allocating buffers (including malformed synthetic IHDR headers), and `rasterize_openpose` never panics on integer overflow or hangs when joint coordinates are `NaN`, `±Inf`, or `±1e9`.
   - If violated: an oversized header or degenerate camera projection panics or OOMs the Rust MCP worker thread or stalls it in a multi-billion-step loop.

## Covered Files and Functions

| Production File | Functions Covered | Verifier File |
|---|---|---|
| `src/dispatch.rs` | `RequestTracker::{enqueue, cancel, begin, finish, is_empty}` | `tests/cancel_ownership_model.rs`, `tests/formal_dispatch_transport_model.rs` |
| `src/bridge.rs` | `BridgeClient::{new, is_desynced, try_clear_desync, send_command}`, `is_probe_command` | `tests/formal_dispatch_transport_model.rs` |
| `src/config.rs` | `validate_path`, `validate_blend_path`, `reject_unsafe_path_chars`, `lower_components` | `tests/formal_sandbox_and_png_bounds.rs` |
| `src/png_ops.rs` | `checked_canvas_len`, `load_png_as_rgba8`, `make_preview_png_base64`, `stitch_quad_view`, `stitch_storyboard`, `rasterize_openpose`, `clip_segment_to_rect`, `draw_thick_line`, `draw_disc` | `tests/formal_sandbox_and_png_bounds.rs` |

## Bounds and Explicit Non-Coverage

- **Bounded request slots:** `cancel_ownership_model` and `formal_dispatch_transport_model` model up to 2 concurrent MCP request slots (`r0`, `r1`) and single-slot bridge jobs. They do not verify >2 simultaneous request IDs or duplicate active IDs sent simultaneously before completion.
- **No OS TOCTOU proof:** `formal_sandbox_and_png_bounds` verifies pure path validation logic and canonicalization at check time. It does not prove immunity to an external process swapping a directory for an NTFS junction between `validate_path` and Blender opening the file.
- **No Python runtime proof here:** Python-side bridge state transitions (`python/bridge/transport.py`) are verified separately in `python/tests/test_state_machine_models.py` and `python/tests/test_fault_injection.py`.
- **Dimension lattice:** `formal_png_canvas_dimension_lattice_bounds` skips allocating valid large canvases above 1,024 pixels during the Cartesian loop to keep runtime under 3 seconds; `4096x4096` exact limit behavior is checked in `src/png_ops.rs` unit tests.

## Interpreting Counterexamples

- A failure in `formal_bfs_coupled_dispatch_and_desync_model` prints the exact shortest `Action` trace (for example `[Enqueue(0), Cancel(0), Begin(0), ...]`) and the violated invariant ID (`I1` through `I5`).
- A failure in `formal_path_sandbox_grammar_exhaustion` prints the exact `candidate` path, `PathAccess`, and unexpected `Ok(...)` return value.
- A failure in `formal_openpose_extreme_joint_coords_never_panic_or_hang` prints the `(u0, u1)` coordinate pair, format, and elapsed duration or panic site.
- **Triage rule:** First check whether production code regressed a real safety invariant (code bug: fix production code with a regression test). Only update a verifier model when the protocol contract itself intentionally changed, then re-verify with a temporary break to confirm the updated check can still fail.
