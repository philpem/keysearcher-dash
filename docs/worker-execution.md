# Worker execution and distribution specification

This document defines the target worker architecture for CPU, GPU and FPGA
execution. It separates implemented behaviour from planned interfaces so the
worker API continues to describe only features that are available.

## Objectives

The worker must:

- run CPU and every usable GPU concurrently without requiring device indices;
- support any number of explicitly configured FPGAs;
- retain a single node identity while scheduling each compute device as an
  independent executor;
- start and perform CPU work when no supported GPU is present;
- ignore unrelated display adapters and installed runtimes with no compatible
  hardware;
- recover each executor's assignment independently after interruption; and
- provide a download-and-run release that requires no `LD_LIBRARY_PATH` or
  `LD_PRELOAD` configuration.

GPU discovery is permissive by default. An unavailable or incompatible GPU
provider does not prevent CPU or FPGA execution. An explicitly required device
is an error if it cannot be initialised and qualified.

## Node and executor model

A node represents one host installation and owns one UUID and bearer
credential. Each independently scheduled compute device is an executor with its
own UUID, benchmark, diagnostic generation, assignment and durable state.

Examples of distinct executors on one node include:

- one configured CPU executor;
- each physical NVIDIA, AMD or Intel GPU;
- each explicitly named FPGA; and
- two devices of the same provider, such as two CUDA GPUs.

Executor identity must not depend on enumeration order. GPU executors use a
stable local hardware identifier, preferring a provider UUID and otherwise a
PCI domain, bus, device and function tuple. FPGA executors use the operator's
stable name. Hardware serial numbers and local device paths remain private to
the worker; the server receives the executor UUID and non-sensitive capability
metadata.

The local state directory has one shared identity and one database per executor:

```text
node.identity
executor-cpu.db
executor-gpu-<stable-id>.db
executor-fpga-<name>.db
```

Removing or reordering hardware must not cause another device to inherit its
executor database.

## CPU admission and accelerator verification

The worker benchmarks the configured CPU thread pool before registering an
automatically selected CPU executor. The default aggregate admission floor is
50,000 candidates per second. `--cpu-min-rate N` changes the floor and zero
disables it. Explicit CPU selection and CPU-specific options make a failure to
meet the floor a startup error; an automatically selected CPU is omitted while
other usable executors continue.

The admission decision applies only to ordinary CPU work. FPGA search results
identify a matching fibre rather than an exact key, so the host CPU must still
enumerate that fibre and independently verify every SIMD match with the portable
reference implementation. Linux x86-64 builds select AVX2 where available and
otherwise use baseline SSE2. FPGA recovery divides one fibre across all host
CPU threads, allowing a CPU that is too slow for useful primary work to retain
its verification role.

## GPU discovery and selection

The worker discovers built-in CUDA GPUs automatically unless the operator
disables discovery or selects a restricted set. HIP and SYCL providers will use
the same controls when their provider modules are implemented:

```text
--gpus auto          Discover every supported GPU; this is the default.
--no-gpus            Disable GPU discovery.
--gpu DEVICE-ID      Restrict execution to a named discovered device.
--require-gpu        Fail if no selected GPU passes initialisation and self-test.
--list-devices       List discovery results without registering executors.
```

Discovery follows these stages:

1. Inspect Linux PCI and Direct Rendering Manager device information for known
   compute vendors: NVIDIA (`0x10de`), AMD (`0x1002`) and Intel (`0x8086`).
2. Ignore other vendors, including Matrox display adapters exposed by remote
   management controllers.
3. Load only the providers applicable to discovered vendors. If platform
   enumeration is unavailable, probe every provider and treat absence as a
   normal result.
4. Ask each provider to enumerate usable compute devices.
5. Deduplicate a physical device exposed by more than one API using its UUID or
   PCI identity.
6. Prefer the native provider: CUDA for NVIDIA, HIP for AMD and SYCL/Level Zero
   for Intel.
7. Run a backend self-test before creating or resuming the executor.

The following conditions are non-fatal during automatic discovery:

- a provider plugin is absent;
- a vendor runtime or driver library is absent;
- a runtime is installed but reports no compatible device;
- a display adapter has no supported compute provider; and
- one device fails initialisation while another executor remains usable.

The worker reports these conditions as concise diagnostics. An explicit device
selection or `--require-gpu` converts the applicable condition into a startup
failure.

## GPU provider interface

GPU providers use a versioned C application binary interface (ABI). CUDA, HIP
and SYCL are built with different compilers and runtimes, so C++ objects,
exceptions and standard-library types must not cross the shared-library
boundary.

The provider ABI supplies:

- provider and ABI versions;
- device enumeration and stable device properties;
- executor creation and destruction;
- benchmarking;
- complete-fibre interval search;
- candidate and contiguous-progress callbacks; and
- status codes with bounded diagnostic text.

The main executable adapts this interface to the internal `SearchBackend`
contract. Providers must report every candidate and must continue through the
complete assigned interval. The main executable verifies every reported
candidate with the portable reference implementation before submitting it.

Provider libraries are loaded from the read-only installation directory using
absolute paths and `dlopen` with `RTLD_NOW | RTLD_LOCAL`. The worker does not
search the current directory or an operator-controlled plugin path.

The initial provider mapping is:

| Provider | Hardware | Runtime boundary |
| --- | --- | --- |
| CUDA | NVIDIA | CUDA runtime included; host NVIDIA driver required |
| HIP | AMD | HIP provider and userspace runtime included where practical; host AMD kernel driver required |
| SYCL/Level Zero | Intel | SYCL provider and userspace runtime included; host Intel Level Zero driver required |

The CUDA implementation is currently linked into the core ELF but is accessed
through provider ABI v1 and the generic host adapter. Moving its provider table
to a shared library must not change executor identity or server protocol.

## FPGA configuration and transports

FPGAs are never inferred from generic serial or PCI devices. The operator names
and configures each board explicitly:

```sh
--fpga fpga-a=uart:/dev/serial/by-id/usb-example-a
--fpga fpga-b=uart:/dev/serial/by-id/usb-example-b
```

Stable `/dev/serial/by-id` paths are preferred to enumeration-dependent names
such as `/dev/ttyUSB0`. Duplicate FPGA names, duplicate exclusive device paths
and unsupported transport schemes are startup errors.

The FPGA compute backend is independent of its transport. The first transport
uses the versioned UART protocol. A later PCI Express implementation can use the
same executor and search interfaces:

```sh
--fpga fpga-c=pcie:0000:05:00.0
```

Each FPGA has an independent executor UUID and state database. A failed FPGA
does not stop CPU, GPU or other FPGA executors unless it was explicitly marked
as required.

## Release formats and library resolution

The release design has two artefacts. The core ELF is implemented; the
multi-GPU AppImage remains planned.

### Core Linux ELF

`keysearcher-linux-x86_64` contains:

- CPU execution;
- FPGA orchestration and transports;
- the NVIDIA CUDA backend;
- SQLite;
- a minimal HTTP, TLS and certificate-validation stack; and
- the C++ and compiler support libraries where static linkage is practical.

The CUDA runtime is included. Absence of an NVIDIA driver or device is a normal
discovery result rather than an ELF loader failure. The executable retains only
unavoidable host boundaries, including glibc and the installed GPU driver.

GitHub Actions builds and verifies this artefact for every pull request and
every push to `master`. The `master` workflow also publishes the
`keysearcher-core-linux-x86_64` build artefact. Its dependency allow-list,
checksum, third-party notices and software bill of materials are generated by
the same pinned container build used during pull-request validation.

### Multi-GPU AppImage

`keysearcher-multigpu-x86_64.AppImage` contains the core executable plus AMD HIP
and Intel SYCL/Level Zero providers and their distributable userspace
dependencies. The AppImage has one user-facing command.

The installed layout is:

```text
usr/bin/keysearcher_worker
usr/lib/
usr/lib/keysearcher/backends/libkeysearcher_hip.so
usr/lib/keysearcher/backends/libkeysearcher_sycl.so
usr/lib/keysearcher/providers/...
```

CMake sets relative `$ORIGIN` RUNPATHs for the executable and providers. Provider
loading uses absolute paths derived from the executable's installation root.
Users do not set `LD_LIBRARY_PATH` or `LD_PRELOAD`.

CI must verify each release in a clean environment with both variables unset.
It must also inspect ELF dependencies, test a machine with no supported GPU and
test installed runtimes that report no matching device. Release output includes
checksums, dependency licences and a software bill of materials.

No separate no-GPU release is planned. The core ELF starts without a GPU and
continues with CPU and configured FPGA executors.

## Control-plane implications

Worker API v1 accepts backend kinds as lowercase identifiers of up to 16
characters, beginning with a letter and otherwise containing letters, digits,
underscores or hyphens. Current kinds include `cpu`, `cuda`, `fpga`, `hip`,
`sycl` and `metal`. Acceptance preserves separate protocol and reputation
identities for qualification providers; it does not imply that a provider is
installed or qualified.

Executor registration distinguishes:

- worker release version;
- backend kind;
- backend or kernel build version;
- a non-secret configuration fingerprint.

The fingerprint identifies a result-compatibility class, not a physical
device. It may cover the provider algorithm/build, runtime compatibility,
non-unique GPU architecture or model, and launch geometry. It must not contain
or hash a hardware UUID, PCI address, serial number, hostname or local stable
ID. Hashing a unique identifier makes it opaque but still linkable. Physical
device identifiers remain local to the worker; the server's random executor
UUID is sufficient to associate work with one executor.

Non-sensitive device capabilities and operator labels remain future additions
to the private health view; they are not part of scheduling policy.

A changed worker, backend or configuration identity advances the executor
configuration generation, clears its benchmark and requires fresh positive and
negative diagnostics. Diagnostic rows and assignment leases retain the backend
version, fingerprint and configuration generation which produced them, so an
operator can inspect old failures and completed work after the executor changes.
These fields are unauthenticated client claims and do not grant trust.

If a provider defect is discovered, an administrator can filter completion
history by the immutable assignment snapshot. Rework quarantines only matching
results and does not penalize node reputation. A work unit which loses its last
independent accepted result becomes disputed and is issued only to a trusted
executor; a work unit with other accepted evidence keeps its validated coverage.

Contributor reputation remains a property of the node and its claimed software
profile. The node is responsible for results submitted by all of its executors;
adding more devices must not create independent pools of honesty reputation.

Executor health and qualification are separate from reputation. The control
plane should retain private operator-visible evidence for each executor and
configuration generation, including:

- backend and kernel build identifiers;
- non-sensitive device model and an optional private operator label;
- the most recent self-test and server diagnostic results;
- consecutive self-test or diagnostic failures;
- the most recent successful audit; and
- whether the executor is qualified, blocked or administratively disabled.

A failed self-test or diagnostic blocks that executor configuration from new
work. An audit disagreement affects node reputation because the server cannot
distinguish faulty hardware from deliberate false evidence. Result quarantine
can still use executor provenance to identify the work produced by the failing
configuration. Executor health data is diagnostic evidence for operators; it
does not grant trust or increase reputation.

## Implementation status and order

Completed milestones are:

1. The core CPU, FPGA and NVIDIA ELF has reproducible static dependencies and
   an ELF dependency allow-list test.
2. The protocol-v2 UART FPGA backend supports multiple explicitly named boards,
   independent executor state and capability validation. The client accepts
   one to eight reported tiles with a positive lane count divided uniformly
   between them, and sizes each request from the information response. Lane
   geometry is an image capability rather than a client compile-time constant.
3. FPGA build `0x00020008` is the retained protocol-v2 image. It reports five
   tiles and 360 lanes, supports the read-only System Monitor telemetry command,
   and has SHA-256
   `a92977f5a03fa781cadf2ff029274ae475f25993ac732df965adfc41b00bcb2d`.
   Hardware qualification covered positive and negative searches, boundary
   fibres, partial masks, simultaneous matches, a 16,581,375-candidate search,
   and 1,000 alternating repeated commands without retry. The exact client
   package still requires its ordinary release-qualification report before a
   beta hold can be removed.
4. Builds `0x00020001` through `0x00020007` contain a repeated-command handshake
   defect which can produce false-negative search results. They are quarantined,
   removed from client releases and must not be used for distributed work. The
   client repeats its fixed positive startup vector after other stateful checks
   so this failure mode prevents executor registration.
5. The published core ELF has been qualified with an NVIDIA GeForce RTX 4060
   and driver 580.196.07. Direct reference-equivalence tests passed, including
   boundary-fibre candidate reporting and 10,000-candidate full, scalar-fibre
   and word-bitsliced comparisons. The server issued both known-answer
   diagnostics through the normal worker API, then a bounded campaign exercised
   CUDA search, candidate submission, server verification, trusted coverage,
   administrator completion and disclosure. The worker benchmark measured
   35,730,092 candidates per second.

The next implementation order is:

1. Qualify the exact beta archive with FPGA build `0x00020008`.
2. Add privacy-bounded field diagnostic bundles for failures on remotely owned
   AMD and Intel systems.
3. Build and smoke-test the multi-GPU AppImage with no loader environment
   overrides, including compile-tested HIP and SYCL providers in beta releases.
4. Complete HIP discovery and kernel equivalence tests on AMD hardware and
   SYCL/Level Zero equivalents on Intel hardware before calling either provider
   hardware-qualified.
5. Add a PCI Express FPGA transport when suitable board and host interfaces are
   available.

Each provider milestone requires independent equivalence tests against the
portable reference, server-issued positive and negative diagnostics, sustained
benchmarking and a release-host smoke test.
