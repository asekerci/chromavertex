# Copilot instructions

## Project scope

ChromaVertex is a community hobby project for cooperative robot networks and
inexpensive VertexBots. This repository contains the shared software platform,
including ESP-IDF components, hardware and algorithm experiments, robot
firmware, documentation, and board-specific configuration.

Keep changes appropriately scoped:

- `components/` contains reusable ESP-IDF components shared across projects.
- `experiments/` contains small standalone programs for testing sensors,
  actuators, cameras, algorithms, and individual robot functions.
- `firmware/` contains the main VertexBot firmware and should remain distinct
  from throwaway or narrowly focused experiments.
- `docs/` contains project documentation and hardware information.

The repository will continue to grow. Do not assume that every ESP-IDF project
uses the same target, pins, peripherals, or dependencies. Inspect the relevant
project's `CMakeLists.txt`, `idf_component.yml`, `sdkconfig.defaults`, README,
and source files before changing it.

## ESP-IDF projects

Work inside the specific project directory rather than at the repository root.
Typical standalone projects live under `experiments/<name>/`, and the complete
firmware will live under `firmware/` or a project directory below it.

Use ESP-IDF's tools for configuration and builds. Common commands, from within
an ESP-IDF project directory, are:

```bash
idf.py reconfigure
idf.py build
idf.py flash monitor
```

Set or change the target explicitly only when required:

```bash
idf.py set-target <target>
```

For a board on a specific serial port:

```bash
idf.py -p /dev/ttyUSB0 flash monitor
```

The local ESP-IDF README or project README is the source of truth for required
targets and hardware setup. Do not infer board pins or PSRAM, flash, camera,
sensor, motor, or radio settings from generic ESP-IDF defaults.

Generated `build/`, `managed_components/`, `sdkconfig`, `dependencies.lock`,
and similar outputs are managed by ESP-IDF or the component manager. Do not
edit them by hand. Prefer updating `CMakeLists.txt`,
`sdkconfig.defaults`, `idf_component.yml`, and `dependencies.lock` through
the appropriate ESP-IDF or component-management workflow.

## Architecture and ownership

- Keep reusable board-independent logic in `components/` when it is useful to
  more than one project.
- Component APIs should have clear headers and implementations owned by the
  component. Declare external dependencies explicitly in the component
  `CMakeLists.txt`.
- Keep experiments focused and independently buildable. Reusable behavior
  belongs in a shared component rather than being copied between experiments.
- Keep main firmware responsibilities organized into components or modules as
  the firmware grows.
- Keep board-specific pin assignments and hardware behavior explicit in named
  constants or configuration, near the code that owns the integration.
- Update project or repository documentation when adding a buildable project,
  a hardware requirement, a new board target, or behavior that affects setup.

## C and ESP-IDF conventions

- Source files use GPL-3.0-or-later SPDX headers. Preserve that licensing style
  in new C sources and public headers.
- Declare component dependencies with `idf_component_register(... REQUIRES ...)`
  when headers or implementation APIs come from those components. Do not rely
  on incidental transitive dependencies.
- Use ESP-IDF `esp_err_t` values and logging for initialization and runtime
  failures. Callers should log the failure, clean up acquired resources, and
  stop or avoid starting a dependent subsystem when initialization fails.
- Do not silently ignore relevant return values.
- Keep periodic or blocking work in FreeRTOS tasks where appropriate. Use
  `vTaskDelay(pdMS_TO_TICKS(...))` for task timing.
- Free any resources owned by the code, especially camera frame buffers,
  allocations, NVS handles, event subscriptions, timers, and task-owned state.
- Use project and board configuration for hardware choices; avoid hard-coded
  assumptions unless the file explicitly defines a board mapping.
- Preserve existing public APIs and behavior unless the requested change
  explicitly alters them.

## Testing and validation

There is no repository-wide unit-test runner unless a project provides one.
The primary executable validation for hardware experiments or firmware is a
real ESP-IDF build and, where hardware is available, a serial monitor check.

For an ESP-IDF change:

1. Inspect the smallest relevant project and run `idf.py reconfigure` only if
   target or configuration inputs changed.
2. Run `idf.py build` in that project.
3. Report hardware checks that could not be performed without a board or the
   required peripherals.

Use the project's README to identify its smoke-test expectations, startup logs,
repeated captures or periodic messages, LED behavior, sensor readings, or other
observable outcomes. Do not claim hardware success unless it was observed.
