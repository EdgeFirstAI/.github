# Self-hosted runner groups

Organisation, not access control. Labels describe what a machine has and are what a workflow selects on; the group just gathers runners under a name. **No group is scoped to a repository list.** Every group is `visibility: all`, reachable by every repository in the organisation. Group settings live in [`runners.json`](runners.json) and are applied by [`apply_runners.py`](../scripts/apply_runners.py) — edit the JSON in a pull request rather than clicking through organisation settings, which is how the fleet drifted from this document in the first place.

This repository is `EdgeFirstAI/.github`, which is public, so `runners.json` names groups only — category configuration, not machines. The fleet's actual composition lives in Confluence ("CICD Pipelines").

A repository access list bounded which repositories could reach a runner, never which events could. It cannot distinguish a fork's pull request from the base repository's own push, because both run under the base repository's name.

Within the shared workflows, [`resolve_lanes.py`](../scripts/resolve_lanes.py) fails closed: `push`, `workflow_dispatch`, `schedule` and `merge_group` are trusted, a `pull_request` is trusted only when its head repository equals the base repository, and every other event degrades to a GitHub-hosted runner. **That guard binds only the jobs that call it.**

## What bounds a fork pull request

Not group scoping, and not `resolve_lanes.py`. On `pull_request` against a public repository GitHub runs the workflow as the fork's head defines it, so a job that names a self-hosted runner directly never passes through the shared workflows at all. Scoping did not gate this either — the repositories that consume these runners are themselves public — though it did bound how many repositories it applied to.

The governing control is the organisation's **fork pull-request approval policy**, which no workflow change can bypass. It must be set so that workflows from external contributors require maintainer approval before they run; `all_external_contributors` is that setting, and the weaker values leave returning contributors ungated. Confirm it with:

```bash
gh api orgs/EdgeFirstAI/actions/permissions/fork-pr-contributor-approval
```

Treat this as the boundary for self-hosted capacity. `resolve_lanes.py` hardens the shared workflows; it cannot constrain a workflow that declines to use them.

## Reconciled settings

`visibility` and `allows_public_repositories` are both declared per group and reconciled, and they travel in a single PATCH. A group narrowed to `selected` through the web UI is drift the converger catches. `allows_public_repositories` must stay `true` — the consuming repositories are themselves public, and that flag gates whether a public repository may use a group at all, so a group flipped to `false` strands every one of them while nothing else looks wrong.

This is the only state `runners.json` tracks; a runner's labels and group membership are applied directly through the API at provisioning time instead (see "Registering a runner" below).

## Applying

```bash
gh auth refresh -h github.com -s admin:org
python3 .github/scripts/apply_runners.py --dry-run   # review
python3 .github/scripts/apply_runners.py             # apply
```

## Registering a runner

**Register with no custom labels.** Do not pass `--labels` to `config.sh` — let the agent assert only its defaults (`self-hosted` plus OS and architecture). A label set there is reasserted by the agent on every reconnect, which fights any label applied afterwards through the API over casing or content. Every custom label is applied through the API instead, once, at provisioning time:

- **A board** gets its labels *derived* from its own registered name — family, identity and equipment, per the label convention below — by [`provision_runner.sh`](../scripts/provision_runner.sh). Group membership is set in the same step via `config.sh --runnergroup boards`. Nothing about a board's identity is stored in this repository: if a board is reflashed or re-registered, re-running its provisioning step reconstructs its labels from its name, the same way every time. The SSH host used to reach a board and the name it registers under are not required to match — see the script's usage comment.
- **A board whose runner does not run as root** needs access to the device nodes its tests open. [`provision_board_access.sh`](../scripts/provision_board_access.sh) gives it that access, and `provision_runner.sh` runs it after registering a board. It grants the nodes listed for the board's family under "Device access" below and nothing else, taking the family from the one family label among the runner's GitHub labels, or from its name when it equals the family or starts with it followed by a hyphen, and reporting `FAMILY_CONFLICT` when the labels name more than one family or a different one from the name: the runner user joins the `edgefirst-ci` group, `/etc/udev/rules.d/99-edgefirst-runner.rules` is rewritten to give that group a read-write ACL entry on each listed node, and the entry is removed from every node the rules no longer match. Before adding the entry, `/etc/udev/edgefirst-ci-grant` sets every other ACL entry on the node to its effective permissions, so the recalculated mask gives no other user or group more access than it had; removing the entry leaves the mask as it is. The user's other group memberships, and every node's owner, group and mode, stay as the board's image sets them. A group or mode an earlier version of the rules file set on a node stays until the board reboots, because udev applies only the permissions a rule sets, so the script reports `REBOOT_NEEDED` until then. A failed `udevadm trigger` or `settle` reports `INCOMPLETE` and removes no entry. It then checks, as the runner user, that every node the rules match opens, and reports `INCOMPLETE` when they match none. It prints the user's groups as `GROUPS`: groups an earlier version of the script added stay until removed by hand, so compare them with the image's defaults after upgrading from it. When the runner service holds different groups from the user's it is drained before the restart: its custom labels are removed so no new job is assigned, and they are restored once it has restarted or the drain has timed out. Run it on its own, with `--dry-run` first, for a board that is already registered, after a reflash, or after changing a family's list.
- **A non-board runner** (a build box, a CUDA host, the Yocto builder) has labels that don't follow a derivable naming pattern, so they're applied by hand with a single `gh api` call when the machine is set up, the same as a board's used to be applied from `runners.json`. This is a one-time step, not an ongoing declarative spec: these machines are stable and don't drift the way a board that gets reflashed does.

## Device access

Each family's list names the nodes the board tests open, matched by udev subsystem, kernel name or driver rather than by node number, which changes between boots and boards. A node every user can already open is not listed. A listed node the user's default groups already reach gets the ACL entry too, so access does not depend on the image's group defaults. A family without a list is reported as `NO_ALLOWLIST` and left unchanged; trace its tests before adding one.

| Family | Match | Nodes | Opened by |
| --- | --- | --- | --- |
| `imx8mp` | `dma_heap` `linux,cma`, `linux,cma-uncached` | DMA heaps | DMA-backed tensors and images |
| | `gpu_class` `galcore` | `/dev/galcore` | GPU and NPU driver, through EGL and GL |
| | `drm` bound to `galcore` | `card0`, `renderD128` | EGL display and render node |
| | `video4linux` bound to `vsiv4l2` | Hantro decoder and encoder | video decode and encode |
| `imx95` | `dma_heap` `linux,cma`, `linux,cma-uncached` | DMA heaps | DMA-backed tensors and images |
| | `misc` `mali0` | `/dev/mali0` | GPU driver, through EGL and GL |
| | `drm` `renderD*` | render node | EGL |
| | `video4linux` bound to `mxc-jpeg`, `wave6-vpu` | JPEG and video decoders and encoders | JPEG and video decode and encode |
| `iq9075` | `dma_heap` `system` | system heap | DMA-backed tensors and images |
| | `drm` `renderD*` | render node | EGL |
| | `kgsl` `kgsl-3d0` | Adreno GPU | GPU driver, through EGL and GL |
| | `video4linux` bound to `msm_vidc_v4l2` | video decoder and encoder | video decode and encode |
| | `video4linux`, `media` bound to `uvcvideo` | USB camera | camera capture |
| `orin` | `drm` `renderD*` | render nodes | EGL |
| | `misc` `nvmap` | `/dev/nvmap` | GPU memory, through EGL and CUDA |
| | `nvidia-gpu-v2` `ctrl`, `prof` | `/dev/nvgpu/igpu0/ctrl`, `prof` | GPU driver, through EGL and CUDA |
| | `nvidia-gpu-v2-power` `power` | `/dev/nvgpu/igpu0/power` | GPU driver, through EGL and CUDA |
| `rpi5` | `dma_heap` `linux,cma`, `system` | DMA heaps | DMA-backed tensors and images |
| | `drm` `renderD*` | render node | EGL |
| | `video4linux`, `media` bound to `rpi-hevc-dec` | HEVC decoder | video decode |
| | `video4linux`, `media` bound to `rp1-cfe`, `pispbe`, `imx708` | CSI-2 receiver, ISP back end, camera sensor | libcamera capture |
| `rk3588` | `dma_heap` `cma`, `cma-uncached`, `system` | DMA heaps | DMA-backed tensors and images |
| | `drm` `renderD*` | render nodes, the RKNPU's included | EGL, and the RKNN runtime |
| `sl1680` | `dma_heap` `reserved`, `system`, `CMA-CUST-reserved`, `system_cust` | DMA heaps | DMA-backed tensors and images, and buffers the VPU reads in place |
| | `misc` `berlin-bm`, `synap` | VPU buffer manager, NPU | VPU buffer registration, and the SyNAP runtime |
| | `video4linux` bound to `synaptics,berlin-vpu` | H.264 decoder and encoder | video decode and encode |

Nodes the tests reach without a grant, because every user can open them: the IQ-9075's `/dev/fastrpc-cdsp`, which the QNN runtime opens read-only; the Orin's `/dev/host1x-fence` and `/dev/nvidia-modeset`; the Raspberry Pi 5's `/dev/dma_heap/vidbuf_cached`; the RK3588's `/dev/mali0`; the SL1680's PowerVR render node.

Nodes no list grants: secure and TrustZone nodes such as the IQ-9075's `qseecom` and its secure DMA heaps; the IQ-9075's camera request manager and sync nodes; the i.MX 8M Plus Hantro control nodes, which only the root VPU daemon opens; GPIO, I2C, SPI, serial, input, sound and KVM nodes.

## Label convention

Labels are generative, not a maintained list: a runner is described by four facts, and its label set follows from them mechanically. This is what lets provisioning derive labels instead of anyone maintaining a table.

- **family** — the processor family, e.g. an NXP i.MX or Rockchip part number, an NVIDIA Jetson line.
- **board** — the board within that family. Omitted when the family name is the whole board (some product lines have no separate board slot).
- **equipment** — zero or more fitted extras (an accelerator, a HAT, a carrier option).
- **bsp** — the pinned BSP version, when known.

| Label | Form |
| --- | --- |
| family | `<family>` |
| identity | `<family>-<board>` |
| pinned BSP | `<identity>-<bsp>` |
| equipment, bare | `<equipment>` |
| equipment, compound | `<identity>-<equipment>` |

Worked examples, using placeholders rather than any specific board:

- A `<family>-<board>` fitted with `<equipment>` generates `<family>`, `<family>-<board>`, `<equipment>` and `<family>-<board>-<equipment>`, plus a pinned-BSP label once the BSP is known.
- A `<family>` whose family name is the whole board, fitted with `<equipment>`, generates `<family>`, `<equipment>` and `<family>-<equipment>` — family and identity coincide, since there is no separate board slot to name, so there is no separate identity label to duplicate.
- A non-board service runner (a build box, a CUDA host, the Yocto builder) carries capability labels only, with no family/identity/equipment structure at all.

**Every label reference is written exactly as GitHub reports it**, so a reader can compare against `gh api .../runners` without translating. New custom labels are lowercase and hyphen-separated. A small number of pre-existing labels keep whatever casing they were first registered with, because GitHub's organisation-wide label registry fixes a label's casing at first creation and the API cannot change it thereafter — check `gh api orgs/EdgeFirstAI/actions/runners` before introducing a label that might collide on casing with one already in use. GitHub's auto-assigned labels are written as GitHub capitalises them: `self-hosted`, `Linux`, `X64`, `ARM64`, `Windows`, `macOS`. Matching is case-insensitive throughout, so none of this costs anything at runtime.

**The bare identity label matches any board of that identity regardless of BSP** — boards of the same identity may deliberately run different BSPs, so a caller using the bare label is robust to that variance by design. A pinned label targets one specific BSP by appending its numeric version to the identity. Version tails are numeric so they never read as an equipment suffix.

**The compound equipment label exists only when the equipment is optional for that identity.** Some units of a given board carry an accelerator and some don't, so a caller can ask for either the family or specifically the equipped ones. Equipment that's intrinsic to every unit of a board (never optional) doesn't earn a compound label — the bare board identity plus the bare capability label is enough, since a compound of the two would never narrow anything beyond what the board identity already does.

`provision_runner.sh`'s `BOARD_FAMILIES` and `CAPABILITY_SUFFIXES` arrays are this convention's vocabulary in code form — extend them there when a new family or equipment type is provisioned, and see Confluence for the fleet's actual current composition.

## Creating a group

```bash
gh api --method POST orgs/EdgeFirstAI/actions/runner-groups \
  -f name=boards -F visibility=all -F allows_public_repositories=true
```

Then add it to `runners.json` and run the apply script.
