# StainPilot Software

This directory contains the host-computer control software for the **StainPilot automated sample-preparation platform**.

The StainPilot software provides a graphical user interface for creating, running, saving, and monitoring automated sample-preparation protocols. It communicates with the embedded Arduino controller through a serial connection and coordinates reagent handling, incubation, and temperature-control operations.

## Features

The software supports:

- Creation of multistep sample-preparation protocols
- Reagent source and destination selection
- Programmable aspiration and dispensing volumes
- Incubation-time control
- Temperature-control settings
- Sequential execution of protocol steps
- Saving and reloading protocols
- Real-time workflow monitoring
- Device-status display
- Manual valve control
- Manual syringe control
- Manual temperature control
- System setup, calibration, and troubleshooting

The same software framework can be used to configure workflows for SMLM staining, sequential SMLM imaging, buffer exchange, fluorescence inactivation, and expansion-microscopy sample preparation.

## Software workflow

A typical StainPilot protocol consists of a sequence of user-defined operations.

For each step, the user specifies parameters such as:

- Reagent source
- Reagent destination
- Transfer volume
- Incubation duration
- Incubation temperature

The software sends the corresponding instructions to the embedded controller, which executes the required valve, syringe, and temperature-control operations.

During execution, the software displays the current protocol step, workflow progress, and device status.


## Installation

### Precompiled Windows version

A precompiled Windows executable is available from the **Releases** section of the main StainPilot GitHub repository.

Download the latest StainPilot release and extract or install the software as instructed.

Connect the StainPilot controller to the computer through USB before launching the application.

### Source version

If you wish to modify or rebuild the software, use the source files provided in this directory.

Any required dependencies and build instructions should be installed according to the software environment used for the current release.

## Connecting to StainPilot

1. Connect the StainPilot controller to the computer using USB.
2. Power on the StainPilot hardware.
3. Launch the StainPilot software.
4. Select the appropriate serial port.
5. Establish communication with the controller.
6. Verify device status before running a protocol.

The host software communicates with the Arduino-based controller through a serial connection.

## Creating a protocol

Users can construct a sample-preparation workflow by adding individual processing steps.

Typical operations include:

- Reagent transfer
- Washing
- Buffer exchange
- Antibody incubation
- Fluorescence inactivation
- Temperature-controlled incubation
- Waste removal

For each operation, the required parameters are entered through the graphical interface.

Protocol steps can be arranged sequentially and saved for later reuse.

## Running a protocol

Before running an automated protocol:

1. Load the specimen into the sample chamber.
2. Load the required reagents into the designated reservoirs.
3. Verify reagent assignments.
4. Confirm fluidic connections.
5. Confirm the selected serial port.
6. Load or create the desired protocol.
7. Review all transfer volumes, incubation times, and temperatures.
8. Start protocol execution.

During operation, the software displays workflow progress and device status.

## Manual control

The software includes manual-control functions for setup, calibration, and troubleshooting.

Users can manually operate:

- Selector valves
- Syringe movement
- Stage temperature

These functions should be used to verify correct hardware operation before running a new or modified automated workflow.

## Supported applications

StainPilot software has been used to coordinate sample preparation for:

- Single-target SMLM
- Sequential SMLM
- Fluorescence inactivation and buffer exchange
- FFPE tissue staining
- Expansion microscopy
- Multiplexed fluorescence sample preparation

Example workflows are available in the `protocols/` directory of the main repository.

## Software and firmware compatibility

The StainPilot software communicates with the firmware through a defined serial communication protocol.

Use compatible software and firmware versions together to ensure correct execution of valve, syringe, and temperature-control commands.

For each public release, the corresponding software and firmware versions should be distributed together.

## Safety

Before automated operation:

- Verify reagent reservoir assignments.
- Check all fluidic connections for leaks.
- Confirm correct syringe-pump movement.
- Verify selector-valve operation.
- Confirm temperature-control operation.
- Monitor the system during initial runs of a new protocol.
- Follow appropriate laboratory safety procedures for biological samples and chemical reagents.

## Related directories

Additional resources are available in the main StainPilot repository:

- `firmware/` — embedded controller firmware
- `protocols/` — example automated workflows
- `hardware/` — hardware design and construction information
- `docs/` — user guides and experimental documentation

## Citation

If you use StainPilot in your research, please cite:

**Ma H., Chen S., Diergaarde B., Schoen R. E., Liu Y.  
StainPilot: an open-source automated sample preparation platform for super-resolution imaging of pathological tissue.**

Publication information will be updated upon publication.

## License

See the `LICENSE` file in the root StainPilot repository.
