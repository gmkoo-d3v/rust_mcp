# blender-mcp Engineering Invariants

Every standing rule in this repository is backed by an automated enforcer. Do not add prose-only rules here without wiring a compiler check, lint, formal verifier, or test.

## Rule to Enforcer Map

| Recurring Mistake / Contract | Automated Enforcer | Exact Command |
|---|---|---|
| Rust lint regressions / dead code / partial-ord NaN traps | Rust clippy gate (`-D warnings`) | `cargo clippy --all-targets -- -D warnings` |
| Duplicate definitions, unused imports, control chars | Structural checker | `python ~/.agents/skills/refactor-verify/scripts/check_structure.py . --unused-imports` |
| Addon `missing 'bl_info'` warning, `read_factory_settings`, bare `except:`, hardcoded user paths, leaked `Popen(stdout=open(...))`, cross-platform addon layout and sandbox parity drift, phantom `scene_read.action`, stale mutation anchors | Repo invariant linter | `python scripts/check_repo_invariants.py` |
| Cancel ownership races, `BridgeClient` desync barrier / probe liveness (`render_capture job_*`, `shutdown`) | Code-linked formal model checker | `cargo test --test cancel_ownership_model --test formal_dispatch_transport_model -- --nocapture` |
| Path sandbox escapes (traversal, trailing dot/space, dangling symlink/junction, DOS device names, ADS, Windows/macOS/Linux Blender config dirs) and PNG overflow/OpenPose NaN/Inf DoS | Formal grammar & lattice verifier | `cargo test --test formal_sandbox_and_png_bounds -- --nocapture` |
| Cross-platform executable/instance/addon path drift, root delimiter splits, POSIX parent watchdog, explicit VSE encoder fallback, universal VSE fonts | Rust and Python platform policy tests plus mutants | `python python/tests/run_all.py python/tests/test_cross_platform_compat.py` |
| Unvalidated tool schema properties / string `"false"` booleans | Negative schema fuzzer | `cargo test --test schema_negative_fuzz` |
| Token exfiltration on `connect`, unvalidated `postprocess.rs` paths, GUI `cleanup_on_exit` isolation | Rust unit tests (`session`, `postprocess`) | `cargo test --lib` |
| GUI addon single-package load, masked 10-char token, zero `missing 'bl_info'` warnings | Headless GUI addon smoke | `python scripts/verify_gui_addon.py --headless-smoke` |
| Guard regressions that tests fail to catch | 164-mutant mutation suite (100% kill target) | `python scripts/mutation_test.py` |
| Full sequential release-quality gate | Unified hammer suite | `python scripts/run_hammer_suite.py --jobs 4` |

## Local Verification Skills

- Formal concurrency/sandbox/PNG verification: `.agents/skills/concurrency-and-sandbox-fv/SKILL.md`
- Headless + live GUI Computer-Use verification: `.agents/skills/verify/SKILL.md`
