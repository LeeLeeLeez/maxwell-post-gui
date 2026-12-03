# MaxwellPost — Ansys Maxwell Winding Import & Post-Processing Workbench

![Python](https://img.shields.io/badge/Python-3.9%2B-blue)
![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey)
![UI](https://img.shields.io/badge/UI-Web%20(React%20%2B%20TypeScript)%20%7C%20Tkinter-0ea5e9)
![License](https://img.shields.io/badge/License-MIT-green)

> A Windows workbench for **Ansys Maxwell / AEDT** PCB winding & planar transformer simulations — turning repetitive model setup and post-processing (PCB winding import, multi-core alignment/duplication, Non-model sectioning, current integration, Ohmic-loss sweeps, field plots, temperature assignment, and offline RL-matrix / T-equivalent extraction) into fast, reproducible one-click workflows **without** invalidating solved results.

![MaxwellPost Preview](docs/screenshot.svg)

---

## Features

### 1. PCB Winding Import Pipeline (3 Stages, Independently Runnable Steps)
Every step can be executed independently in any order, with clear prerequisite reminders whenever a required parameter (such as target design or positioning hole) has not been chosen yet.

- **Stage ① — Source Winding Design**:
  - List all open projects and designs in the running AEDT session.
  - Perform copper material round-trip (`copper → air → copper`) to normalize material references.
- **Stage ② — Target Design & Multi-Core Alignment**:
  - Duplicate a core-containing target design with an automatic timestamp suffix.
  - Isolate a selected target positioning hole and delete all other legacy copper solids.
  - Transfer all copper solids across designs from the winding source to the target design.
  - Rotate imported winding copper by `-90°` around the Z axis (automatically excluding the retained positioning hole).
  - Align the winding-side positioning hole onto the target positioning hole (editable target hole name for independent reruns).
  - Align remaining core groups based on the relative offset between the 1st positioning hole and 1st core group — **automatically duplicates the 1st core group to all remaining positioning holes** when only a single core group exists (supports unassigned core materials and non-uniform array pitches).
- **Stage ③ — Secondary & Primary Excitation Setup**:
  - Batch-delete `SGND*` copper solids.
  - Volume-match secondary winding solids from a selected reference and create sections at the 135° chamfer (`auto` or custom offset).
  - Batch-create `Coil Terminal` excitations (`Number of Conductor = 1`) and group into `WindingSec_A` / `WindingSec_B` by X sign.
  - One-click primary excitation pipeline on 2 selected primary winding solids (`split → top-face sweep → subtract → separate → material → half-height XY section → Coil Terminal → WindingPri_A / WindingPri_B`).

### 2. Simulation Post-Processing & Model Utilities
- **Overview & Design Scanner**: Scan active design objects, solve setups, sweep variables, and solve points; batch-clean sections, `OLD_` prefixes, field-calculator expressions, reports, and field plots; batch-update field-plot color scales.
- **Winding Management**: Batch-create (`Current` / `Voltage` / `External`) and batch-delete windings.
- **Ohmic Loss & Loss Bar Chart**: Generate `OhmicLoss_<object>` expressions in batch, cache full-report sweep values, and plot interactive comparison bar charts with zero repeated AEDT queries.
- **Current Integral & Irms Bar Chart**: Automatically create Non-model sections (`YZ / ZX / XY`), build `I_vs_Phase` reports, and compute `Irms` bar charts with cut-plane orientation self-checks.
- **Volume Sorting & Matching**: Sort copper solids by volume, filter by reference volume / XY tolerance / Z bounds, and push hits directly to any processing stack.
- **Current Density (`J`) Field Plots**: Batch-create `Mag_J` and `Vector_J` overlays with surface-only mode, custom min/max/levels, and camera view presets (`top_zm90`, `top`).
- **Temperature Assignment**: Read and batch-assign object temperatures with thermal dependency and feedback options.
- **Offline RL-Matrix & T-Equivalent Calculator**: Pure-NumPy offline tool (**no Ansys AEDT required**) supporting Maxwell matrix text and `*_PAR*.sd` import, multi-segment series/parallel port grouping, Kron reduction, T-equivalent parameter extraction (`k`, `n`, `Lkp`, `Lks`, `Lm`), and CSV export.

---

## Quick Start

### Option A — Standalone Windows Executable (Recommended)
1. Download `MaxwellPost_OinkUI.exe` from the [Releases](https://github.com/LeeLeeLeez/maxwell-post-gui/releases) page.
2. Double-click `MaxwellPost_OinkUI.exe` — it silently starts the local server (`http://127.0.0.1:8771/`) and opens a standalone Microsoft Edge app window (falling back to your default browser if Edge is unavailable).
3. The **Matrix Equivalent** tab works offline out of the box. For AEDT features, open **Overview / Scan → Environment Settings** and point to a Python executable that has `pyaedt` installed (for example, `env\Scripts\python.exe`).

### Option B — Run from Source
```bash
# 1. Clone the repository
git clone https://github.com/LeeLeeLeez/maxwell-post-gui.git
cd maxwell-post-gui

# 2. Install Python dependencies (for the Web UI server & offline Matrix calculator)
pip install numpy

# 3. Launch the Web UI (prebuilt frontend is included in web/dist/)
python server.py
# Or on Windows: double-click run.cmd (or pythonw server.py for silent startup)
```

> **Legacy Tkinter UI**: Still available via `run-tk.cmd` or `python aedt_gui.py` (requires `tkinter`, `numpy`, `matplotlib`, and `pillow`).

---

## Prerequisites & Ansys AEDT Setup

### Two-Interpreter Architecture
MaxwellPost launches AEDT jobs in a dedicated worker subprocess, so the **UI interpreter** and the **PyAEDT worker interpreter** can be either the same environment or two separate Python installations:

| Role | Required Packages | Used For |
|---|---|---|
| **UI Server (`server.py`)** | Python 3.9+, `numpy`, `tkinter` (file dialogs) | Web UI server, offline RL-Matrix & T-equivalent calculator |
| **AEDT Worker (`aedt_gui_backend.py`)** | Python 3.9–3.13, `pyaedt >= 0.9`, `numpy >= 1.24` | All live AEDT operations (scanning, PCB winding import, sectioning, integrals, plots, temperature) |

### Tested Environment
- **OS**: Windows 10 / 11 (x64)
- **Ansys AEDT**: 2021 R2 – 2026 R1 (`v261`, tested on Electronics Desktop 2026 R1 & 2023 R1)
- **Python**: 3.12 (UI) / 3.13 (PyAEDT worker)
- **PyAEDT**: `>= 0.9` (tested with `1.4.0`)

### Configuring AEDT Connection (`aedt_env.py`)
1. Start Ansys Electronics Desktop and open your Maxwell 3D project.
2. Update the top of `aedt_env.py` to match your local AEDT installation and gRPC port:
   ```python
   AEDT_VERSION = "2026.1"                                    # e.g. "2025.1", "2026.1"
   AEDT_ROOT    = r"D:\Program Files\ANSYS Inc\v261\AnsysEM"  # local AnsysEM folder
   GRPC_PORT    = 50051                                       # AEDT gRPC port
   ```
3. Verify the AEDT gRPC port is listening (`0` means reachable):
   ```bash
   python -c "import socket; s=socket.socket(); s.settimeout(2); print(s.connect_ex(('127.0.0.1', 50051)))"
   ```
4. If you change the gRPC port, update both `aedt_env.py` (`GRPC_PORT`) and `api/store.py` (`GRPC_PORT`).

---

## Packaging a Standalone Executable

```bash
# Optional: rebuild frontend (requires Node.js 18+)
cd web
npm install
npm run build
cd ..

# Build single-file executable -> dist/MaxwellPost_OinkUI.exe
py -3.12 -m PyInstaller MaxwellPostWeb.spec --noconfirm --clean
```

---

## Project Structure

```text
.
├── server.py                    # Local HTTP API server & Web UI host (127.0.0.1:8771)
├── api/
│   ├── store.py                 # Thread-safe session state, config & logging
│   ├── runner_service.py        # Subprocess runner & AEDT task orchestration
│   ├── matrix_service.py        # RL-matrix & T-equivalent API wrapper
│   └── dialog_service.py        # Native Windows file open/save dialogs
├── web/
│   ├── src/                     # React 18 + TypeScript + Vite frontend source
│   └── dist/                    # Prebuilt static frontend bundle (ready to run)
├── aedt_gui_backend.py          # PyAEDT backend CLI (scan, winding flow, plots, loss, temp)
├── current_integral_pipeline.py # Non-model sectioning + current integral report pipeline
├── aedt_env.py                  # AEDT gRPC session & environment guard
├── section_cs.py                # Coordinate system & sectioning utilities
├── indcalc_core.py              # Pure-NumPy RL-matrix reduction & T-equivalent solver
├── aedt_gui.py                  # Legacy Tkinter desktop GUI
├── MaxwellPostWeb.spec          # PyInstaller spec for dist/MaxwellPost_OinkUI.exe
├── run.cmd                      # Windows Web UI launcher (Edge app mode)
├── run-tk.cmd                   # Legacy Tkinter launcher
└── docs/                        # Documentation assets
```

### Using `indcalc_core.py` Standalone
`indcalc_core.py` has zero AEDT dependencies and can be imported directly in your own Python scripts:

```python
import indcalc_core as ic

names, R, L = ic.parse_matrix_rl(text, r_unit="ohm", l_unit="uH")
Lp = ic.compute_port_matrix(L, names, ports, keep_unused_open=True)
te = ic.compute_t_equiv(Lp, port_names, prim="P", sec="S")
print(te["k"], te["n"], te["Lkp"], te["Lks"], te["Lm"])
```

---

## Safety Notes

1. **Back up before modifying geometry.** AEDT gRPC operations do not maintain a reliable programmatic undo stack.
2. **Back up `.aedtresults` together with `.aedt`.** Solved field data is stored under `<project>.aedtresults/<design>.results/`, not inside the `.aedt` file itself.
3. **Non-model sections.** All post-processing section sheets created by this tool are enforced as Non-model so existing simulation solutions remain intact.
4. **Verify active design.** Most post-processing actions target the currently active design in AEDT; double-check the active project/design before running batch operations.

---

## FAQ

**Q: The UI connects to AEDT, but scanning finds no objects.**  
A: Make sure a Maxwell 3D design is open and active in AEDT, and confirm `GRPC_PORT` matches AEDT's listening port (default `50051`).

**Q: Matrix extraction shows a `1×1` matrix.**  
A: Only one winding is assigned in the design's Matrix setup. Open `Excitations → Matrix` in Maxwell and include all target windings in the same Matrix.

**Q: Does MaxwellPost support Maxwell 2D?**  
A: It is currently built for Maxwell 3D (`AC Magnetic` / `EddyCurrent`, `Magnetostatic`, and `Transient`). Maxwell 2D sectioning and integration workflows are not yet supported.

**Q: Can I run individual steps in the PCB Winding Import workflow without running earlier steps?**  
A: Yes. Every step across Stages ①–③ can be triggered independently. If a step requires a target design or positioning hole name, you can pick/enter it directly in the top toolbar, or the UI will prompt you with the exact prerequisite step.

---

## Contributing

Issues and pull requests are welcome. Before opening a PR:
- Never commit `.aedt`, `.aedtresults/`, credentials, or local log files (already ignored in `.gitignore`).
- Avoid hardcoding machine-specific absolute paths; prefer environment variables or relative paths.
- For geometry-modifying features, preserve Non-model handling for post-processing sheets.

---

## License

[MIT](LICENSE) © 2026 joey

> This is an independent community project and is not affiliated with Ansys, Inc.  
> Ansys, Maxwell, AEDT, and Electronics Desktop are trademarks of Ansys, Inc.
