
# StainPilot Firmware

This directory contains the embedded firmware for the **StainPilot automated sample-preparation platform**.

The firmware runs on an **Arduino Nano Every** and communicates with the StainPilot host software through a serial connection. It receives protocol commands from the computer and coordinates the fluid-handling and temperature-control hardware during automated sample preparation.

## Functions

The firmware controls the main hardware operations of StainPilot, including:

- Selector-valve positioning
- Syringe-pump aspiration and dispensing
- Reagent routing
- Waste routing
- Temperature regulation
- Timed incubation
- Device-status reporting
- Communication with the StainPilot graphical user interface

These operations are combined by the host software to execute automated workflows for SMLM staining, sequential labeling, buffer exchange, fluorescence inactivation, and expansion-microscopy sample preparation.

## Hardware

The current firmware is designed for the StainPilot control system based on:

- Arduino Nano Every
- Multiport selector valves
- Motorized syringe pump
- Temperature sensor
- Thermoelectric cooler/heater
- H-bridge temperature-control driver
- Cooling fan
- Host computer connected through USB serial communication

Detailed wiring and hardware configuration are provided in the StainPilot Hardware Construction Guide.

## Directory structure

```text
firmware/
├── README.md
└── StainPilot_Firmware/
    └── StainPilot_Firmware.ino
```

## Installation

1. Install the Arduino IDE.
2. Connect the Arduino Nano Every to the computer through USB.
3. Open:

```text
StainPilot_Firmware/StainPilot_Firmware.ino
```

4. Select the appropriate Arduino Nano Every board and serial port.
5. Compile and upload the firmware to the controller.
6. Restart the StainPilot control software and establish the serial connection.

## Communication with the host software

The StainPilot graphical user interface sends protocol instructions to the Arduino controller through a serial connection.

During execution, the firmware interprets these instructions and performs the corresponding hardware operations, including valve switching, syringe movement, temperature regulation, and timed incubation.

The controller also returns device status and protocol-progress information to the host software for display and logging.

## Workflow execution

A typical automated operation follows this sequence:

1. The host software sends a protocol instruction.
2. The firmware interprets the requested operation and parameters.
3. The required valve position is selected.
4. The syringe pump performs aspiration or dispensing when required.
5. The temperature-control module regulates the specimen stage to the programmed temperature.
6. The firmware maintains the requested incubation period.
7. Spent reagent is routed to waste when required.
8. Device status is returned to the host software.
9. The system proceeds to the next protocol step.

## Temperature control

The firmware provides closed-loop control of the temperature-regulated specimen stage.

This allows StainPilot to support incubation conditions ranging from antibody-labeling temperatures to the thermal processing required for expansion microscopy, including cold monomer infiltration, gelation, and high-temperature homogenization.

## Manual control and calibration

The StainPilot host software also provides manual-control functions for system setup, calibration, and troubleshooting. Through the graphical interface, users can manually control:

- Selector-valve positions
- Syringe movement
- Stage temperature

These functions are useful for verifying hardware operation before running an automated protocol.

## Safety

Before operating the system:

- Verify all tubing and fluidic connections.
- Confirm that reagents are connected to the correct reservoir positions.
- Verify syringe-pump direction and travel limits.
- Confirm correct valve operation before automated reagent delivery.
- Monitor the system when operating at elevated temperatures.
- Follow appropriate laboratory safety procedures for all chemicals and biological specimens.

## Related documentation

Additional information is available in the main StainPilot repository:

- StainPilot Software User Guide
- StainPilot Hardware Construction Guide
- StainPilot Experimental Protocols
- Example SMLM protocols
- Example sequential SMLM protocols
- Example expansion-microscopy protocols

## Citation

If you use the StainPilot firmware or platform in your research, please cite:

**Ma H., Chen S., Diergaarde B., Schoen R. E., Liu Y.  
StainPilot: an open-source automated sample preparation platform for super-resolution imaging of pathological tissue.**

Publication information will be updated upon publication.

## License

See the `LICENSE` file in the root StainPilot repository.
