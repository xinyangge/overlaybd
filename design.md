# Overlaybd: C++ to Rust Rewrite — Design Document

> **Status:** Draft — for review and iteration before implementation begins.

---

## 1. Goal

Rewrite [overlaybd](https://github.com/containerd/overlaybd) from C++ to Rust, producing a binary-compatible, functionally equivalent implementation that passes all existing tests (ported to Rust where necessary).

---

## 2. What This Project Is

Overlaybd is a block-level container image format and TCMU (Target Core Module Userspace) daemon that provides:

- **Virtual block devices** backed by stacked, lazily-loaded image layers
- **LSMT** (Log-Structured Merge Tree) — the layering format that merges multiple block-based layers using a linearized B+ tree with AVX-512 acceleration
- **ZFile** — a seekable compression format enabling online decompression of individual blocks without reading the full file
- **Lazy-loading via HTTP** — blocks are fetched from OCI registries on demand
- **Multiple cache backends** — full-file, OCF (Intel Open CAS Framework), download, and gzip caches
- **CLI tools** — `overlaybd-create`, `overlaybd-commit`, `overlaybd-zfile`, `overlaybd-merge`, `overlaybd-apply`, `turboOCI-apply`

The C++ implementation is built on [PhotonLibOS](https://github.com/alibaba/PhotonLibOS), a custom high-performance async I/O and coroutine framework.

---

## 3. Scope

### 3.1 In-Scope

| Component | C++ Location | Description |
|-----------|-------------|-------------|
| LSMT core | `src/overlaybd/lsmt/` | Layer file R/W, index, merging, compaction |
| ZFile | `src/overlaybd/zfile/` | Seekable compressed format, CRC32 |
| Cache system | `src/overlaybd/cache/` | cached_fs, store, full_file_cache, download_cache, gzip_cache |
| GZIP indexing | `src/overlaybd/gzindex/` | Random-access GZIP index creation |
| TAR handling | `src/overlaybd/tar/` | TAR header parsing, EROFS image construction |
| TCMU daemon | `src/main.cpp` | SCSI command handler, event loop |
| Image service | `src/image_file.cpp`, `src/image_service.cpp` | Virtual block device lifecycle |
| Prefetching | `src/prefetch.cpp`, `src/bk_download.cpp` | Trace-guided prefetch, background download |
| Registry client | `src/overlaybd/registryfs/` | OCI registry HTTP v1/v2 client |
| CLI tools | `src/tools/` | Six command-line utilities |
| **All tests** | `src/overlaybd/*/test/` | ~3,050 lines of C++ tests, to be ported to Rust |

### 3.2 Out-of-Scope (Initially)

- OCF cache (`cache/ocf_cache/`) — depends on the closed-source Intel Open CAS Framework C library; stub/FFI bridge deferred to a later phase
- QAT hardware acceleration — deferred, no production Rust crate available
- EROFS stress tests — deferred to later phase (require kernel EROFS module)

---

## 4. Key Challenges

### 4.1 PhotonLibOS Replacement

The entire C++ codebase assumes PhotonLibOS coroutines and its custom file I/O abstractions (`IFile`, `IFileSystem`, `IStream`). Every file operation, socket call, and mutex uses Photon primitives.

**Plan:** Replace with [Tokio](https://tokio.rs/) async runtime. All `IFile`/`IFileSystem` abstractions become Rust traits backed by `tokio::fs` or `tokio-uring`. A thin compatibility shim layer (Rust traits mirroring `IFile` / `IFileSystem`) will make the port systematic.

### 4.2 LSMT Binary Format Compatibility

The LSMT format uses tightly-packed bit-field structs (e.g., the 128-bit `SegmentMapping` with sub-word-boundary fields: 50-bit offset, 14-bit length, 55-bit moffset, 1-bit zeroed, 8-bit tag). These must be reproduced byte-for-byte to remain compatible with existing layer blobs.

**Plan:** Implement the bit-field layout manually in Rust using explicit bit manipulation. Add round-trip serialization tests against known-good binary fixtures extracted from the C++ test suite.

### 4.3 ZFile Binary Format Compatibility

The ZFile header is a 512-byte structure with CRC32 checksums and optional dictionary support. The index section is an array of `uint32_t` compressed block sizes, optionally itself compressed.

**Plan:** Same approach as LSMT — manual struct serialization with binary fixture tests.

### 4.4 AVX-512 / SIMD Acceleration

The LSMT lookup path uses AVX-512 intrinsics for fast B+ tree search. The CRC32 path optionally uses ISA-L (Intel Intelligent Storage Acceleration Library) or DSA.

**Plan:**
- B+ tree lookup: use `std::simd` (stabilizing) or the `wide` crate for SIMD; fall back to scalar for non-x86 targets
- CRC32: use the `crc32c` crate (hardware-accelerated via SSE4.2/ARM CRC) — already covers the common case; ISA-L/DSA support deferred

### 4.5 TCMU Interface

The daemon communicates with the Linux kernel via TCMU's shared-memory ring buffer (`/dev/uio*`). The C++ code uses `libtcmu` directly.

**Plan:** Write Rust unsafe bindings to `libtcmu` via `bindgen`. The TCMU event loop maps naturally to a Tokio task.

### 4.6 HTTP Registry Client

The registry client uses Photon's HTTP client. In Rust, replace with `reqwest` (Tokio-native) for HTTP/1.1 and HTTP/2 registry access including authentication token handling.

### 4.7 Test Framework Port

The C++ tests use Google Test (gtest) with Photon test harnesses. Each test file must be ported to Rust's built-in `#[test]` / `#[tokio::test]` framework, preserving the same test logic and assertions.

---

## 5. Dependency Mapping

| C++ Dependency | Rust Replacement |
|---------------|-----------------|
| PhotonLibOS (coroutines, I/O) | `tokio` + `tokio-uring` |
| libcurl | `reqwest` |
| libaio | `tokio-uring` or `io-uring` crate |
| openssl | `rustls` + `webpki` (or `openssl` crate via FFI) |
| libzstd | `zstd` crate |
| lz4 | `lz4` crate |
| zlib/gzip | `flate2` crate |
| CRC32 | `crc32c` crate |
| libnl3 | `neli` crate or direct `netlink` |
| libtcmu | FFI bindings via `bindgen` |
| libext2fs | FFI bindings via `bindgen` (or `ext4` crate) |
| yaml-cpp | `serde_yaml` |
| gtest | Rust built-in `#[test]` + `tokio::test` |

---

## 6. Architecture

The Rust project will be a Cargo workspace:

```
overlaybd-rs/
├── Cargo.toml                  # workspace
├── crates/
│   ├── lsmt/                   # LSMT layer format (lib)
│   ├── zfile/                  # ZFile compression format (lib)
│   ├── cache/                  # Cache backends (lib)
│   ├── gzindex/                # GZIP random-access index (lib)
│   ├── tar/                    # TAR parsing + EROFS builder (lib)
│   ├── registryfs/             # OCI registry HTTP client (lib)
│   ├── tcmu/                   # TCMU bindings + daemon loop (lib)
│   ├── image-service/          # Image file + service lifecycle (lib)
│   ├── prefetch/               # Prefetching + background download (lib)
│   └── common/                 # Shared types, traits, errors
├── src/
│   └── main.rs                 # overlaybd-tcmu daemon binary
└── tools/
    ├── overlaybd-create/
    ├── overlaybd-commit/
    ├── overlaybd-zfile/
    ├── overlaybd-merge/
    ├── overlaybd-apply/
    └── turbooci-apply/
```

---

## 7. Phased Implementation Plan

### Phase 1 — Foundation (Core Data Structures + Formats)

**Goal:** Implement LSMT and ZFile format parsing/writing with full test coverage. No async I/O yet — use synchronous `std::fs` to keep it simple.

Deliverables:
1. `crates/common` — shared types (`SegmentMapping`, error types, file traits)
2. `crates/lsmt` — header/trailer parsing, index serialization, segment lookup (including B+ tree logic), layer merging
3. `crates/zfile` — header parsing, block decompression (lz4, zstd, zlib), CRC32 verification, seekable reads
4. Port `lsmt/test/test.cpp` (1,032 lines) → `crates/lsmt/tests/`
5. Port `zfile/test/test.cpp` (363 lines) → `crates/zfile/tests/`

### Phase 2 — Async I/O + Cache

**Goal:** Wire in Tokio, implement cache backends, add GZIP index support.

Deliverables:
1. Async file trait (`AsyncReadAt`, `AsyncWriteAt`) implemented over `tokio::fs`
2. `crates/cache` — cached_fs, store, full_file_cache, download_cache, gzip_cache
3. `crates/gzindex` — GZIP index creation + random-access reading
4. Port `cache/test/cache_test.cpp` (558 lines) → `crates/cache/tests/`
5. Port `gzindex/test/test.cpp` (666 lines) → `crates/gzindex/tests/`

### Phase 3 — TAR / EROFS + Registry Client

**Goal:** TAR parsing, EROFS image building, OCI registry HTTP client.

Deliverables:
1. `crates/tar` — TAR header parsing/generation, EROFS builder
2. `crates/registryfs` — v1/v2 registry client using `reqwest`, token auth
3. Port `tar/test/test.cpp` (431 lines) → `crates/tar/tests/`

### Phase 4 — TCMU Daemon + Image Service

**Goal:** Complete the daemon: SCSI command handling, image lifecycle, prefetching.

Deliverables:
1. `crates/tcmu` — `bindgen`-generated bindings to `libtcmu`, async event loop via Tokio
2. `crates/image-service` — image file abstraction, service lifecycle, config parsing
3. `crates/prefetch` — trace-guided prefetch, background download
4. Port `test/image_service_test.cpp` → integration tests

### Phase 5 — CLI Tools

**Goal:** Port all six command-line utilities.

Deliverables:
1. `tools/overlaybd-{create,commit,zfile,merge,apply}` + `turbooci-apply`
2. CLI argument parsing via `clap`

### Phase 6 — Hardening + Parity

**Goal:** Full test pass, performance benchmarks vs. C++ baseline, CI setup.

Deliverables:
1. All ported tests passing under `cargo test`
2. Benchmark suite (`criterion`) for LSMT lookup and ZFile decompression
3. GitHub Actions CI running `cargo test` + `cargo clippy` + `cargo fmt --check`
4. Binary compatibility validation: run Rust tools on LSMT/ZFile blobs produced by the C++ tools and vice versa

---

## 8. Test Strategy

Each C++ test file is ported to a corresponding Rust integration test module:

| C++ Test | Lines | Rust Location |
|----------|-------|---------------|
| `lsmt/test/test.cpp` | 1,032 | `crates/lsmt/tests/lsmt_tests.rs` |
| `zfile/test/test.cpp` | 363 | `crates/zfile/tests/zfile_tests.rs` |
| `cache/test/cache_test.cpp` | 558 | `crates/cache/tests/cache_tests.rs` |
| `gzindex/test/test.cpp` | 666 | `crates/gzindex/tests/gzindex_tests.rs` |
| `tar/test/test.cpp` | 431 | `crates/tar/tests/tar_tests.rs` |
| `test/image_service_test.cpp` | — | `crates/image-service/tests/` |

Tests that write/read binary blobs will use the same temp-directory patterns as the C++ tests. Where C++ tests use `ASSERT_EQ`/`EXPECT_EQ`, Rust tests use `assert_eq!`. Async tests use `#[tokio::test]`.

Binary fixture files (known-good LSMT layers, ZFile blobs) will be committed to `tests/fixtures/` and used for cross-compatibility testing between the C++ and Rust implementations.

---

## 9. Risks and Mitigations

| Risk | Likelihood | Mitigation |
|------|-----------|------------|
| PhotonLibOS I/O semantics differ subtly from Tokio | High | Comprehensive integration tests; run both implementations on same test blobs |
| Bit-field layout in SegmentMapping wrong on non-x86 | Medium | Unit tests with hardcoded binary round-trips; CI on x86 and aarch64 |
| TCMU `libtcmu` API changes across kernel versions | Low | Pin kernel version in CI; document version requirement |
| OCF cache (closed-source Intel dependency) cannot be ported | High | Explicitly deferred; document as out-of-scope in Phase 1–5 |
| AVX-512 not available on all CI hosts | Medium | Make SIMD path optional at compile time; always test scalar fallback |
| Performance regression vs. C++ | Medium | Criterion benchmarks in Phase 6; profile hot paths (LSMT lookup, ZFile decompression) |

---

## 10. Open Questions (for discussion before starting)

1. **Binary compatibility scope:** Should the Rust daemon be able to read LSMT/ZFile blobs written by the C++ tools, and vice versa, from day one? Or is format compatibility only required at the end?

2. **Async runtime:** Tokio is the obvious choice, but `io-uring` (via `tokio-uring` or `monoio`) would be closer to Photon's libaio model. Which do we prefer?

3. **OCF cache:** Stub it out (always miss), skip it entirely, or write FFI bindings to the closed-source library?

4. **SIMD:** Implement the AVX-512 LSMT lookup using Rust's `std::simd` (nightly), a stable SIMD crate, or defer to a scalar implementation initially?

5. **Scope of "passing all tests":** The EROFS stress tests and `image_service_test` require a running Linux kernel with TCMU/EROFS modules. Should those be integration tests gated behind a feature flag, or do we target them in CI?

6. **Naming:** Keep the crate names as `overlaybd-lsmt`, etc., or use a fresh namespace?

---

*This document should be reviewed and the open questions resolved before Phase 1 begins.*
