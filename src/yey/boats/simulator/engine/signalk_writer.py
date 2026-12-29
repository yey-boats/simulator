# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# signalk/sim/modules/signalk_writer.py
from __future__ import annotations
import asyncio
import contextlib
import json
import math
from datetime import datetime, UTC
from typing import Any
import websockets  # type: ignore[import]
from yey.boats.simulator.engine.command_listener import is_unauthorized  # type: ignore[import]
from yey.boats.simulator.engine.navigator import NavState, engine_rpm, engine_fuel_L_h  # type: ignore[import]
from yey.boats.simulator.engine.route import haversine_nm, great_circle_bearing  # type: ignore[import]
from yey.boats.simulator.engine.electrical import ElecState  # type: ignore[import]
from yey.boats.simulator.engine.systems import SystemsState  # type: ignore[import]
from yey.boats.simulator.engine.lights import LightsState  # type: ignore[import]
from yey.boats.simulator.engine.schedule import SimState  # type: ignore[import]
from yey.boats.simulator.engine.weather import WeatherPoint  # type: ignore[import]
from yey.boats.simulator.config import DEFAULT_BOAT_DRAFT_M, DEFAULT_TRANSDUCER_DEPTH_M  # type: ignore[import]

SELF_MMSI    = "235177007"
MS_TO_KTS    = 1.94384
BATTERY_WH_J = 14400 * 3600   # 1200 Ah × 12 V, in joules
EARTH_R_M    = 6371000.0      # mean earth radius, metres (for cross-track)

# Boat vertical geometry — single source of truth in config. GEBCO gives depth
# below the surface D; the two reported depths derive from it (D - draft and
# D - transducer depth).
DRAFT_M = DEFAULT_BOAT_DRAFT_M
TRANSDUCER_DEPTH_M = DEFAULT_TRANSDUCER_DEPTH_M

# ──────────────────────────────────────────────────────────────────────────────
# SignalK metadata — sent once at startup via PUT to /api/vessels/self/{path}/meta
# Manufacturer "Rusty Boats"; model names are affectionate fictions.
# ──────────────────────────────────────────────────────────────────────────────
_RB = "Rusty Boats"

_METADATA: dict[str, dict] = {
    # ── Navigation ── RB-SKYHOOK-3000: 10 Hz GPS chartplotter ────────────
    "navigation.position": {
        "description": "GPS lat/lon fix", "units": "deg", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-SKYHOOK-3000"},
    },
    "navigation.speedOverGround": {
        "description": "GPS speed over ground", "units": "m/s", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-SKYHOOK-3000"},
    },
    "navigation.courseOverGroundTrue": {
        "description": "GPS course over ground (true)", "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-SKYHOOK-3000"},
    },
    "navigation.headingTrue": {
        "description": "Fluxgate compass heading, true north", "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-POINTY-END-200"},
    },
    "navigation.speedThroughWater": {
        "description": "Paddlewheel speed through water", "units": "m/s", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-PADDLEWHEEL-PRO"},
    },
    "navigation.attitude.roll": {
        "description": "IMU heel angle, +stbd down", "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-HEELY-FEELY"},
    },
    "navigation.log": {
        "description": "Cumulative trip odometer", "units": "m", "timeout": 10,
        "source": {"manufacturer": _RB, "model": "RB-PADDLEWHEEL-PRO"},
    },
    "navigation.state": {
        "description": "Voyage state: motored/sailing/moored/bora_hold", "timeout": 10,
        "source": {"manufacturer": _RB, "model": "RB-SKYHOOK-3000"},
    },
    # ── Wind ── RB-WINDY-MC-WINDFACE: triaxial masthead unit ─────────────
    "environment.wind.angleApparent": {
        "description": "Apparent wind angle, +stbd", "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-WINDY-MC-WINDFACE"},
    },
    "environment.wind.speedApparent": {
        "description": "Apparent wind speed", "units": "m/s", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-WINDY-MC-WINDFACE"},
    },
    "environment.wind.angleTrueWater": {
        "description": "True wind angle over water, +stbd", "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-WINDY-MC-WINDFACE"},
    },
    "environment.wind.speedTrue": {
        "description": "True wind speed over water", "units": "m/s", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-WINDY-MC-WINDFACE"},
    },
    "environment.wind.directionTrue": {
        "description": "True wind direction, rel. true north", "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-WINDY-MC-WINDFACE"},
    },
    "environment.wind.gust": {
        "description": "True wind gust speed (forecast peak)", "units": "m/s", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-WINDY-MC-WINDFACE"},
    },
    # ── Performance ── RB-POLAR-BEAR: polar-table performance computer ───
    "performance.velocityMadeGood": {
        "description": "VMG toward/away from true wind (polar-derived)",
        "units": "m/s", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-POLAR-BEAR"},
    },
    "performance.polarSpeed": {
        "description": "Expected boat speed from polar at current TWA/TWS",
        "units": "m/s", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-POLAR-BEAR"},
    },
    "performance.polarSpeedRatio": {
        "description": "Actual STW / polar speed (1.0 = on the polar)",
        "units": "ratio", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-POLAR-BEAR"},
    },
    "performance.targetAngle": {
        "description": "VMG-optimal TWA for current TWS, current tack side",
        "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-POLAR-BEAR"},
    },
    "performance.beatAngle": {
        "description": "Optimal upwind TWA for current TWS", "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-POLAR-BEAR"},
    },
    "performance.gybeAngle": {
        "description": "Optimal downwind TWA for current TWS", "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-POLAR-BEAR"},
    },
    "performance.targetSpeed": {
        "description": "VMG-optimal boat speed at target TWA for current TWS",
        "units": "m/s", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-POLAR-BEAR"},
    },
    "performance.targetVmgToWaypoint": {
        "description": "Sail-POTENTIAL VMG toward the active mark (polar-optimal; not actual VMG)",
        "units": "m/s", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-POLAR-BEAR"},
    },
    # ── Depth ── RB-DEPTHY-DEEP: 200 kHz single-beam depth sounder ───────
    "environment.depth.belowSurface": {
        "description": "Water depth below the surface (charted depth)", "units": "m", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-DEPTHY-DEEP"},
    },
    "environment.depth.belowKeel": {
        "description": "Water depth below keel", "units": "m", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-DEPTHY-DEEP"},
    },
    "environment.depth.belowTransducer": {
        "description": "Water depth below the hull transducer", "units": "m", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-DEPTHY-DEEP"},
    },
    "environment.water.temperature": {
        "description": "Sea water temperature at the transducer", "units": "K", "timeout": 10,
        "source": {"manufacturer": _RB, "model": "RB-DEPTHY-DEEP"},
    },
    # ── Meteo/swell ── RB-CLOUD-WHISPERER: Open-Meteo forecast, 1 h cache
    "environment.water.swell.height": {
        "description": "Significant wave height (Open-Meteo forecast)",
        "units": "m", "timeout": 3600,
        "source": {"manufacturer": _RB, "model": "RB-CLOUD-WHISPERER"},
    },
    "environment.water.swell.period": {
        "description": "Dominant wave period (forecast)", "units": "s", "timeout": 3600,
        "source": {"manufacturer": _RB, "model": "RB-CLOUD-WHISPERER"},
    },
    "environment.water.swell.direction": {
        "description": "Swell direction, met convention (forecast)",
        "units": "rad", "timeout": 3600,
        "source": {"manufacturer": _RB, "model": "RB-CLOUD-WHISPERER"},
    },
    "environment.outside.temperature": {
        "description": "Air temp at 2 m (Open-Meteo forecast)", "units": "K", "timeout": 3600,
        "source": {"manufacturer": _RB, "model": "RB-CLOUD-WHISPERER"},
    },
    "environment.outside.pressure": {
        "description": "Sea-level air pressure (forecast)", "units": "Pa", "timeout": 3600,
        "source": {"manufacturer": _RB, "model": "RB-CLOUD-WHISPERER"},
    },
    "environment.outside.humidity": {
        "description": "Relative humidity 0–1 (forecast)", "units": "ratio", "timeout": 3600,
        "source": {"manufacturer": _RB, "model": "RB-CLOUD-WHISPERER"},
    },
    # ── Temperatures ── RB-THERMO-INATOR: 1-Wire sensor bus ──────────────
    "propulsion.main.coolantTemperature": {
        "description": "Volvo D4-55 coolant temp", "units": "K", "timeout": 10,
        "source": {"manufacturer": _RB, "model": "RB-THERMO-INATOR"},
    },
    "propulsion.genset.coolantTemperature": {
        "description": "Genset coolant temp", "units": "K", "timeout": 10,
        "source": {"manufacturer": _RB, "model": "RB-THERMO-INATOR"},
    },
    "environment.inside.waterHeater.temperature": {
        "description": "Calorifier water temp", "units": "K", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-THERMO-INATOR"},
    },
    "environment.inside.saloon.temperature": {
        "description": "Saloon air temp", "units": "K", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-THERMO-INATOR"},
    },
    "environment.inside.cabin.forwardDouble.temperature": {
        "description": "Forward double cabin air temp", "units": "K", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-THERMO-INATOR"},
    },
    "environment.inside.cabin.portAft.temperature": {
        "description": "Port aft cabin air temp", "units": "K", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-THERMO-INATOR"},
    },
    "environment.inside.cabin.starboardAft.temperature": {
        "description": "Stbd aft cabin air temp", "units": "K", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-THERMO-INATOR"},
    },
    # ── Battery ── RB-JUICE-GAUGE-LFP: 1200 Ah LiFePO4 shunt monitor ─────
    "electrical.batteries.house.voltage": {
        "description": "House bank voltage (1200 Ah LiFePO4)", "units": "V", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-JUICE-GAUGE-LFP"},
    },
    "electrical.batteries.house.current": {
        "description": "House bank current, +charging −load", "units": "A", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-JUICE-GAUGE-LFP"},
    },
    "electrical.batteries.house.stateOfCharge": {
        "description": "House bank SOC 0–1", "units": "ratio", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-JUICE-GAUGE-LFP"},
    },
    "electrical.batteries.house.temperature": {
        "description": "Battery bank temperature", "units": "K", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-JUICE-GAUGE-LFP"},
    },
    "electrical.batteries.house.capacity.nominal": {
        "description": "Nominal capacity (14 400 Wh)", "units": "J", "timeout": 86400,
        "source": {"manufacturer": _RB, "model": "RB-JUICE-GAUGE-LFP"},
    },
    "electrical.batteries.house.capacity.remaining": {
        "description": "Estimated remaining energy", "units": "J", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-JUICE-GAUGE-LFP"},
    },
    "electrical.batteries.house.power": {
        "description": "House bank net power, +charging −load", "units": "W", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-JUICE-GAUGE-LFP"},
    },
    # ── Solar ── RB-SUNSHINE-HARVESTER: 40 A MPPT controller ─────────────
    "electrical.solar.1.power": {
        "description": "Solar array output power", "units": "W", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SUNSHINE-HARVESTER"},
    },
    "electrical.solar.1.current": {
        "description": "Solar MPPT output current", "units": "A", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SUNSHINE-HARVESTER"},
    },
    "electrical.solar.1.voltage": {
        "description": "Solar MPPT output voltage", "units": "V", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SUNSHINE-HARVESTER"},
    },
    # ── Alternator ── RB-ALTERNATOR-PRO: 120 A engine alternator shunt ───
    "electrical.alternators.1.power": {
        "description": "Engine alternator charging power", "units": "W", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-ALTERNATOR-PRO"},
    },
    "electrical.alternators.1.current": {
        "description": "Engine alternator output current", "units": "A", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-ALTERNATOR-PRO"},
    },
    # ── Genset ── RB-NOISY-BOX-5KVA: diesel genset charger ───────────────
    "electrical.chargers.genset.power": {
        "description": "Genset charging power", "units": "W", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-NOISY-BOX-5KVA"},
    },
    # ── Inverter ── RB-WALL-WART-3000: DC-AC inverter/charger ────────────
    "electrical.inverter.1.state": {
        "description": "Inverter state: invert/charge/off/passthrough", "timeout": 10,
        "source": {"manufacturer": _RB, "model": "RB-WALL-WART-3000"},
    },
    "electrical.inverter.1.dc.power": {
        "description": "Total DC bus load power", "units": "W", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-WALL-WART-3000"},
    },
    "electrical.inverter.1.ac.power": {
        "description": "Total AC appliance load power", "units": "W", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-WALL-WART-3000"},
    },
    # ── Nav lights ── RB-SWITCH-A-ROO: NMEA-2000 switch panel ────────────
    "electrical.switches.navLights.state": {
        "description": "COLREGS nav lights master (true = any nav light on)", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SWITCH-A-ROO"},
    },
    "electrical.switches.portLight.state": {
        "description": "Port red nav light (COLREGS Rule 21, 112.5° arc)", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SWITCH-A-ROO"},
    },
    "electrical.switches.starboardLight.state": {
        "description": "Stbd green nav light (COLREGS Rule 21, 112.5° arc)", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SWITCH-A-ROO"},
    },
    "electrical.switches.sternLight.state": {
        "description": "Stern white light (COLREGS Rule 21, 135° arc)", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SWITCH-A-ROO"},
    },
    "electrical.switches.mastheadLight.state": {
        "description": "Masthead steaming light, motor only (COLREGS Rule 23, 225° arc)",
        "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SWITCH-A-ROO"},
    },
    "electrical.switches.steeringLight.state": {
        "description": "Alias for mastheadLight (steaming light)", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SWITCH-A-ROO"},
    },
    "electrical.switches.anchorLight.state": {
        "description": "All-round white anchor light (COLREGS Rule 30)", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SWITCH-A-ROO"},
    },
    "electrical.switches.deckLight.state": {
        "description": "Deck floodlight, moored/night only; random exponential timer", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SWITCH-A-ROO"},
    },
    # ── Cabin dimmers ── RB-DIMMER-DELUXE: 4-zone PWM LED dimmer ─────────
    "electrical.switches.saloonLight.state": {
        "description": "Saloon overhead LED on/off", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-DIMMER-DELUXE"},
    },
    "electrical.switches.saloonLight.dimmer": {
        "description": "Saloon LED brightness 0–1 (0 = off)", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-DIMMER-DELUXE"},
    },
    "electrical.switches.forwardCabinLight.state": {
        "description": "Forward double cabin LED on/off", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-DIMMER-DELUXE"},
    },
    "electrical.switches.forwardCabinLight.dimmer": {
        "description": "Forward cabin LED brightness 0–1", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-DIMMER-DELUXE"},
    },
    "electrical.switches.portAftCabinLight.state": {
        "description": "Port aft cabin LED on/off", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-DIMMER-DELUXE"},
    },
    "electrical.switches.portAftCabinLight.dimmer": {
        "description": "Port aft cabin LED brightness 0–1", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-DIMMER-DELUXE"},
    },
    "electrical.switches.stbdAftCabinLight.state": {
        "description": "Stbd aft cabin LED on/off", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-DIMMER-DELUXE"},
    },
    "electrical.switches.stbdAftCabinLight.dimmer": {
        "description": "Stbd aft cabin LED brightness 0–1", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-DIMMER-DELUXE"},
    },
    "electrical.switches.instrumentLight.dimmer": {
        "description": "Chart table backlight brightness 0–1", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-DIMMER-DELUXE"},
    },
    # ── Pumps ── RB-SOGGY-SENSOR: bilge float + water pressure switch ─────
    "electrical.switches.bilgePump.state": {
        "description": "Bilge pump; auto-on when float switch triggers", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SOGGY-SENSOR"},
    },
    "electrical.switches.waterPump.state": {
        "description": "Pressurised fresh water pump; on when tap demand detected", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SOGGY-SENSOR"},
    },
    # ── Propulsion ── RB-VROOM-METER: Volvo D4-55 CAN-bus gauge ──────────
    "propulsion.main.state": {
        "description": "Main engine state: started / stopped", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-VROOM-METER"},
    },
    "propulsion.main.revolutions": {
        "description": "Engine shaft speed in Hz (RPM÷60). "
                      "Cruise 2200 RPM ≈ 36.7 Hz, max 3000 RPM = 50 Hz",
        "units": "Hz", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-VROOM-METER"},
    },
    "propulsion.main.runTime": {
        "description": "Cumulative engine running time (engine-hours), monotonic across restarts",
        "units": "s", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-VROOM-METER"},
    },
    "propulsion.genset.state": {
        "description": "Genset state: starting / running / stopped", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-NOISY-BOX-5KVA"},
    },
    "propulsion.genset.revolutions": {
        "description": "Genset shaft speed in Hz (50 Hz at 3000 RPM)", "units": "Hz", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-NOISY-BOX-5KVA"},
    },
    # ── Tanks ── RB-SLOSH-O-METER: capacitive fill sensors ───────────────
    "tanks.freshWater.0.currentLevel": {
        "description": "Forward fresh water tank, fill ratio 0–1", "units": "ratio", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SLOSH-O-METER"},
    },
    "tanks.freshWater.1.currentLevel": {
        "description": "Aft fresh water tank, fill ratio 0–1", "units": "ratio", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SLOSH-O-METER"},
    },
    "tanks.fuel.0.currentLevel": {
        "description": "Stbd diesel tank, fill ratio 0–1", "units": "ratio", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SLOSH-O-METER"},
    },
    "tanks.fuel.1.currentLevel": {
        "description": "Port diesel tank, fill ratio 0–1", "units": "ratio", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SLOSH-O-METER"},
    },
    "tanks.blackWater.0.currentLevel": {
        "description": "Forward holding tank, fill ratio 0–1", "units": "ratio", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SLOSH-O-METER"},
    },
    "tanks.blackWater.1.currentLevel": {
        "description": "Mid holding tank, fill ratio 0–1", "units": "ratio", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SLOSH-O-METER"},
    },
    "tanks.blackWater.2.currentLevel": {
        "description": "Aft holding tank, fill ratio 0–1", "units": "ratio", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SLOSH-O-METER"},
    },
    # ── Fuel flow ── RB-FUEL-FLOW-PRO: turbine in-line flow meters ────────
    "propulsion.fuel.0.consumption": {
        "description": "Main engine fuel flow (m³/s). At cruise: ~1.39e-6 m³/s (5 L/h)",
        "units": "m3/s", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-FUEL-FLOW-PRO"},
    },
    "propulsion.fuel.1.consumption": {
        "description": "Genset fuel flow (m³/s). Running: ~5.56e-7 m³/s (2 L/h)",
        "units": "m3/s", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-FUEL-FLOW-PRO"},
    },
    "propulsion.main.fuel.rate": {
        "description": "Main engine fuel rate (standard path; = fuel.0.consumption)",
        "units": "m3/s", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-FUEL-FLOW-PRO"},
    },
    # ── Course / next waypoint ── RB-PLOTTER-9000: legacy v1 rhumbline course.
    # The v2 Course API (put_active_route + @signalk/course-provider) publishes
    # navigation.course.calcValues.*, which the firmware does NOT subscribe to.
    # The firmware (and other v1 consumers) read navigation.courseRhumbline.*,
    # so the sim hand-publishes those legs here from its own route state.
    "navigation.courseRhumbline.nextPoint.distance": {
        "description": "Distance to the next waypoint (rhumbline)", "units": "m", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-PLOTTER-9000"},
    },
    "navigation.courseRhumbline.nextPoint.bearingTrue": {
        "description": "Bearing to the next waypoint, true", "units": "rad", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-PLOTTER-9000"},
    },
    "navigation.courseRhumbline.bearingTrackTrue": {
        "description": "Course to steer along the active leg, true", "units": "rad", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-PLOTTER-9000"},
    },
    "navigation.courseRhumbline.crossTrackError": {
        "description": "Cross-track error, + to starboard of the leg", "units": "m", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-PLOTTER-9000"},
    },
    # ── Engine diagnostics ── RB-VROOM-METER: Volvo D4-55 CAN-bus gauge ──────
    "propulsion.main.oilPressure": {
        "description": "Engine oil pressure (f(rpm); ~250 kPa idle, ~450 kPa cruise)",
        "units": "Pa", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-VROOM-METER"},
    },
    "propulsion.main.exhaustTemperature": {
        "description": "Wet-exhaust gas temperature (raw-water cooled)", "units": "K", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-THERMO-INATOR"},
    },
    # ── Starter bank ── RB-JUICE-GAUGE-LFP: cranking-bank monitor ────────────
    "electrical.batteries.starter.voltage": {
        "description": "Starter (cranking) bank voltage; dips on crank", "units": "V", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-JUICE-GAUGE-LFP"},
    },
    "electrical.batteries.starter.stateOfCharge": {
        "description": "Starter bank SOC 0–1", "units": "ratio", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-JUICE-GAUGE-LFP"},
    },
    "electrical.batteries.starter.current": {
        "description": "Starter bank current, +charging −crank", "units": "A", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-JUICE-GAUGE-LFP"},
    },
    # ── GNSS ── RB-SKYHOOK-3000: GPS chartplotter ────────────────────────────
    "navigation.gnss.satellites": {
        "description": "Satellites used in the fix", "units": "count", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SKYHOOK-3000"},
    },
    "navigation.gnss.horizontalDilution": {
        "description": "Horizontal dilution of precision (HDOP)", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SKYHOOK-3000"},
    },
    "navigation.gnss.methodQuality": {
        "description": "Fix quality: 'GNSS Fix' / 'no GNSS'", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SKYHOOK-3000"},
    },
    "navigation.gnss.antennaAltitude": {
        "description": "GNSS antenna altitude above the waterline", "units": "m", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-SKYHOOK-3000"},
    },
    "navigation.rateOfTurn": {
        "description": "Rate of turn, + to starboard (from heading delta)",
        "units": "rad/s", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-POINTY-END-200"},
    },
    # ── Autopilot ── RB-OTTO-PILOT: simulated autopilot ──────────────────────
    "steering.autopilot.state": {
        "description": "Autopilot mode: standby/auto/wind/route", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-OTTO-PILOT"},
    },
    "steering.autopilot.target.headingMagnetic": {
        "description": "Autopilot target heading (magnetic)", "units": "rad", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-OTTO-PILOT"},
    },
    "steering.autopilot.target.windAngleApparent": {
        "description": "Autopilot target wind angle (wind mode)", "units": "rad", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-OTTO-PILOT"},
    },
    "steering.rudderAngle": {
        "description": "Rudder angle, + to starboard", "units": "rad", "timeout": 5,
        "source": {"manufacturer": _RB, "model": "RB-OTTO-PILOT"},
    },
    # ── Magnetic compass ── RB-NORTH-ISH-9: electronic binnacle compass ──────
    "navigation.headingMagnetic": {
        "description": "Magnetic heading (compass heading corrected for deviation)",
        "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-NORTH-ISH-9"},
    },
    "navigation.headingCompass": {
        "description": "Raw compass heading, before deviation correction",
        "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-NORTH-ISH-9"},
    },
    "navigation.magneticDeviation": {
        "description": "Compass deviation at the current heading (from the swing table), +E",
        "units": "rad", "timeout": 3,
        "source": {"manufacturer": _RB, "model": "RB-NORTH-ISH-9"},
    },
    "navigation.magneticVariation": {
        "description": "Magnetic variation at the current position, +E (true = magnetic + var)",
        "units": "rad", "timeout": 10,
        "source": {"manufacturer": _RB, "model": "RB-NORTH-ISH-9"},
    },
    # ── AIS ── RB-SHOUTY-BOX-B: Class B SOTDMA AIS transponder (own ship) ────
    "sensors.ais.class": {
        "description": "Own-ship AIS transponder class (A/B)", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SHOUTY-BOX-B"},
    },
    "sensors.ais.transmitting": {
        "description": "AIS transponder transmitting own-ship reports (false = silent mode)",
        "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SHOUTY-BOX-B"},
    },
    "sensors.ais.navigationalStatus": {
        "description": "AIS navigational status broadcast for own ship", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SHOUTY-BOX-B"},
    },
    "sensors.ais.reportingInterval": {
        "description": "Own-ship AIS position report interval (SOTDMA, speed-dependent)",
        "units": "s", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SHOUTY-BOX-B"},
    },
    "sensors.ais.targetsTracked": {
        "description": "AIS targets received within 25 nM", "units": "count", "timeout": 60,
        "source": {"manufacturer": _RB, "model": "RB-SHOUTY-BOX-B"},
    },
    "sensors.ais.fromBow": {
        "description": "AIS GNSS antenna distance from the bow (static data)",
        "units": "m", "timeout": 600,
        "source": {"manufacturer": _RB, "model": "RB-SHOUTY-BOX-B"},
    },
    "sensors.ais.fromCenter": {
        "description": "AIS GNSS antenna offset from the centreline, +stbd (static data)",
        "units": "m", "timeout": 600,
        "source": {"manufacturer": _RB, "model": "RB-SHOUTY-BOX-B"},
    },
    # ── VHF / DSC ── RB-CHATTY-CATHY-25: fixed-mount 25 W VHF, Class D DSC ───
    "communication.vhf.channel": {
        "description": "VHF radio selected channel", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-CHATTY-CATHY-25"},
    },
    "communication.vhf.dualWatch": {
        "description": "VHF dual watch on (selected channel + Ch 16)", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-CHATTY-CATHY-25"},
    },
    "communication.vhf.transmitPower": {
        "description": "VHF transmit power setting: high (25 W) / low (1 W)", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-CHATTY-CATHY-25"},
    },
    "communication.vhf.transmitting": {
        "description": "VHF currently transmitting (PTT keyed)", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-CHATTY-CATHY-25"},
    },
    "communication.dsc.mmsi": {
        "description": "MMSI programmed into the DSC radio", "timeout": 600,
        "source": {"manufacturer": _RB, "model": "RB-CHATTY-CATHY-25"},
    },
    "communication.dsc.positionAvailable": {
        "description": "DSC radio has a valid GNSS position to send with a distress call",
        "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-CHATTY-CATHY-25"},
    },
    # ── Radar ── RB-BLIP-O-MATIC-4G: 18-inch solid-state broadband radome ────
    "sensors.radar.state": {
        "description": "Radar state: transmit / standby", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-BLIP-O-MATIC-4G"},
    },
    "sensors.radar.range": {
        "description": "Radar display range (auto-range)", "units": "m", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-BLIP-O-MATIC-4G"},
    },
    "sensors.radar.targetsTracked": {
        "description": "Radar (MARPA) targets tracked within the current range",
        "units": "count", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-BLIP-O-MATIC-4G"},
    },
    # ── Refrigeration ── RB-CHILLY-WILLY: fridge/freezer temperature monitor ─
    "environment.inside.refrigerator.temperature": {
        "description": "Fridge compartment temperature", "units": "K", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-CHILLY-WILLY"},
    },
    "environment.inside.freezer.temperature": {
        "description": "Freezer compartment temperature", "units": "K", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-CHILLY-WILLY"},
    },
    # ── Shore power ── RB-UMBILICAL-16: 16 A shore-power inlet monitor ───────
    "electrical.shorePower.connected": {
        "description": "Shore power cable connected and live", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-UMBILICAL-16"},
    },
    "electrical.shorePower.voltage": {
        "description": "Shore power inlet AC voltage (0 when unplugged)",
        "units": "V", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-UMBILICAL-16"},
    },
    "electrical.shorePower.current": {
        "description": "Shore power inlet AC current", "units": "A", "timeout": 30,
        "source": {"manufacturer": _RB, "model": "RB-UMBILICAL-16"},
    },
}

# Known electrical loads (name → human label) for dynamic metadata generation
_LOAD_LABELS: dict[str, str] = {
    "fridge":       "Compressor fridge",
    "watermaker":   "Watermaker (RO desalinator)",
    "nav":          "Navigation electronics",
    "instruments":  "Instruments (MFD + sensors)",
    "lighting":     "Interior LED lighting",
    "wifi":         "WiFi router and network gear",
    "cooker":       "AC induction cooker",
    "boiler":       "Calorifier immersion heater",
    "kettle":       "Electric kettle",
    "coffeemaker":  "Coffee maker",
    "hvac":         "Air conditioning unit",
    "bilge_pump":   "Bilge pump motor",
    "water_pump":   "Fresh water pressure pump",
}


def _metadata_items(extra_load_names: list[str] | None = None) -> list[tuple[str, dict]]:
    """Full metadata list: static paths + dynamic electrical-load paths."""
    items: list[tuple[str, dict]] = list(_METADATA.items())
    for name in (extra_load_names or []):
        label = _LOAD_LABELS.get(name, name.replace("_", " ").title())
        items.append((
            f"electrical.loads.{name}.power",
            {"description": f"{label} power draw", "units": "W", "timeout": 5,
             "source": {"manufacturer": _RB, "model": "RB-WALL-WART-3000"}},
        ))
        items.append((
            f"electrical.loads.{name}.state",
            {"description": f"{label} on/off", "timeout": 5,
             "source": {"manufacturer": _RB, "model": "RB-WALL-WART-3000"}},
        ))
    return items


def _ts(utc_now: datetime) -> str:
    return utc_now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _v(path: str, value: Any) -> dict:
    return {"path": path, "value": value}


def _cross_track_m(lat1: float, lon1: float, lat2: float, lon2: float,
                   lat3: float, lon3: float) -> float:
    """Signed cross-track distance (m) of point 3 from the great-circle path
    1→2 (leg start → leg end). + = point 3 is to starboard (right) of the
    leg, − = to port (left), matching the SignalK crossTrackError convention.
    """
    d13 = haversine_nm(lat1, lon1, lat3, lon3) * 1852.0 / EARTH_R_M  # angular, rad
    theta13 = math.radians(great_circle_bearing(lat1, lon1, lat3, lon3))
    theta12 = math.radians(great_circle_bearing(lat1, lon1, lat2, lon2))
    return math.asin(math.sin(d13) * math.sin(theta13 - theta12)) * EARTH_R_M


def _course_values(lat: float, lon: float,
                   prev_wp: tuple[str, float, float] | None,
                   next_wp: tuple[str, float, float] | None) -> list[dict]:
    """Legacy v1 rhumbline course legs from the sim's own route state, for
    firmware/consumers that don't read the v2 Course API. Empty when there is
    no active next waypoint."""
    if next_wp is None:
        return []
    _, nlat, nlon = next_wp
    out = [
        _v("navigation.courseRhumbline.nextPoint.distance",
           haversine_nm(lat, lon, nlat, nlon) * 1852.0),
        _v("navigation.courseRhumbline.nextPoint.bearingTrue",
           math.radians(great_circle_bearing(lat, lon, nlat, nlon))),
    ]
    # Course-to-steer and cross-track need the leg origin. With a previous
    # waypoint we use the true leg (prev→next); steering directly to the
    # waypoint (no distinct origin) degrades gracefully to BTW with zero XTE.
    if prev_wp is not None and (prev_wp[1], prev_wp[2]) != (nlat, nlon):
        _, plat, plon = prev_wp
        out.append(_v("navigation.courseRhumbline.bearingTrackTrue",
                      math.radians(great_circle_bearing(plat, plon, nlat, nlon))))
        out.append(_v("navigation.courseRhumbline.crossTrackError",
                      _cross_track_m(plat, plon, nlat, nlon, lat, lon)))
    else:
        out.append(_v("navigation.courseRhumbline.bearingTrackTrue",
                      math.radians(great_circle_bearing(lat, lon, nlat, nlon))))
        out.append(_v("navigation.courseRhumbline.crossTrackError", 0.0))
    return out


def _autopilot_values(ap: Any, hdg_deg: float, variation_deg: float = 0.0) -> list[dict]:
    """SignalK delta values for the autopilot from its current state.

    The autopilot steers in TRUE degrees internally; ``variation_deg`` (+E)
    converts the published magnetic target (magnetic = true - variation)."""
    s = ap.state
    state_label = s.mode if s.engaged else "standby"
    out = [
        _v("steering.autopilot.state", state_label),
        _v("steering.rudderAngle", math.radians(s.rudder_deg)),
    ]
    if s.mode == "wind" and s.target_wind_angle_deg is not None:
        out.append(_v("steering.autopilot.target.windAngleApparent",
                      math.radians(s.target_wind_angle_deg)))
    target_hdg = s.target_heading_deg if s.target_heading_deg is not None else hdg_deg
    target_rad = math.radians(target_hdg)
    out.append(_v("steering.autopilot.target.headingMagnetic",
                  math.radians((target_hdg - variation_deg) % 360.0)))
    out.append(_v("steering.autopilot.target.headingTrue", target_rad))
    return out


# ── Equipment models (compass / AIS / VHF / radar / fridge / shore power) ──
# Pure functions of the sim's own state so every value stays consistent with
# the published position, heading, speed and voyage state.

# Standard radar display ranges (nM) the auto-range picks from.
_RADAR_RANGES_NM = (0.75, 1.5, 3.0, 6.0, 12.0)
_AIS_RX_RANGE_NM = 25.0       # typical Class B receive range on a masthead antenna
_AIS_ANTENNA_FROM_BOW_M = 12.6  # stern-arch GNSS antenna on a 13.7 m (45 ft) hull
_AIS_ANTENNA_FROM_CENTER_M = 0.4


def _magnetic_variation_deg(lat: float, lon: float) -> float:
    """Approximate magnetic variation (+E, degrees) for the Adriatic/Ionian.

    A planar fit to WMM-2025 declination at Venice (~4.0 E), Split (~5.0 E)
    and Corfu (~4.6 E). Good to a few tenths of a degree in the sim's cruising
    area; clamped so a far-off start position can't produce nonsense."""
    var = 4.0 + 0.5 * (lon - 12.3) + 0.55 * (lat - 45.4)
    return max(-15.0, min(15.0, var))


def _compass_deviation_deg(compass_deg: float) -> float:
    """Residual deviation (+E, degrees) from the compass swing table: a classic
    A + B·sin + C·cos curve, within ±2.5 degrees like a well-swung installation."""
    h = math.radians(compass_deg)
    return 0.4 + 1.6 * math.sin(h) - 1.0 * math.cos(h)


def _compass_values(hdg_true_deg: float, variation_deg: float) -> list[dict]:
    """headingMagnetic / headingCompass / deviation / variation, exactly
    consistent with headingTrue: true = magnetic + variation and
    magnetic = compass + deviation (SignalK conventions, +E)."""
    mag = (hdg_true_deg - variation_deg) % 360.0
    compass = mag
    for _ in range(3):  # deviation is tabulated against COMPASS heading
        compass = (mag - _compass_deviation_deg(compass)) % 360.0
    deviation = ((mag - compass + 180.0) % 360.0) - 180.0
    return [
        _v("navigation.headingMagnetic",   math.radians(mag)),
        _v("navigation.headingCompass",    math.radians(compass)),
        _v("navigation.magneticDeviation", math.radians(deviation)),
        _v("navigation.magneticVariation", math.radians(variation_deg)),
    ]


def _ais_nav_status(state: SimState) -> str:
    if state == SimState.SAILING:
        return "under way sailing"
    if state == SimState.MOTORED:
        return "under way using engine"
    return "at anchor"  # MOORED / BORA_HOLD: the sim lies at anchor (anchor light on)


def _ais_report_interval_s(sog_kts: float, state: SimState) -> float:
    """Class B SOTDMA reporting rate (ITU-R M.1371): 3 min when slow/at anchor,
    30 s at 2-14 kn, 15 s at 14-23 kn, 5 s above."""
    if state in (SimState.MOORED, SimState.BORA_HOLD) or sog_kts < 2.0:
        return 180.0
    if sog_kts < 14.0:
        return 30.0
    if sog_kts < 23.0:
        return 15.0
    return 5.0


def _radar_auto_range_nm(nearest_nm: float | None) -> float:
    """Auto-range: smallest standard range showing the nearest target with a
    25 % margin; 3 nM with no traffic around."""
    if nearest_nm is None:
        return 3.0
    for r in _RADAR_RANGES_NM:
        if nearest_nm * 1.25 <= r:
            return r
    return _RADAR_RANGES_NM[-1]


def _equipment_values(nav: NavState, elec: ElecState, state: SimState,
                      utc_now: datetime, variation_deg: float,
                      ais_target_ranges_m: list[float] | None,
                      gnss_quality: str | None) -> list[dict]:
    underway = state in (SimState.SAILING, SimState.MOTORED)
    ranges_nm = sorted(d / 1852.0 for d in (ais_target_ranges_m or []))
    nearest_nm = ranges_nm[0] if ranges_nm else None
    out = _compass_values(nav.hdg_deg, variation_deg)

    # AIS transponder: own-ship status + what it's hearing.
    out += [
        _v("sensors.ais.class",              "B"),
        _v("sensors.ais.transmitting",       True),
        _v("sensors.ais.navigationalStatus", _ais_nav_status(state)),
        _v("sensors.ais.reportingInterval",  _ais_report_interval_s(nav.sog_kts, state)),
        _v("sensors.ais.targetsTracked",
           sum(1 for r in ranges_nm if r <= _AIS_RX_RANGE_NM)),
        _v("sensors.ais.fromBow",            _AIS_ANTENNA_FROM_BOW_M),
        _v("sensors.ais.fromCenter",         _AIS_ANTENNA_FROM_CENTER_M),
    ]

    # VHF/DSC: watching 16, low power at anchor. PTT follows the electrical
    # model's VHF load (25 W while transmitting, 5 W receive).
    out += [
        _v("communication.vhf.channel",          16),
        _v("communication.vhf.dualWatch",        underway),
        _v("communication.vhf.transmitPower",    "high" if underway else "low"),
        _v("communication.vhf.transmitting",     elec.loads.get("vhf", 0.0) > 5.0),
        _v("communication.dsc.mmsi",             SELF_MMSI),
        _v("communication.dsc.positionAvailable", gnss_quality != "no GNSS"),
    ]

    # Radar: transmitting while under way, standby at anchor.
    if underway:
        rng_nm = _radar_auto_range_nm(nearest_nm)
        radar_targets = min(10, sum(1 for r in ranges_nm if r <= rng_nm))  # 10-target MARPA
        out += [
            _v("sensors.radar.state",          "transmit"),
            _v("sensors.radar.range",          rng_nm * 1852.0),
            _v("sensors.radar.targetsTracked", radar_targets),
        ]
    else:
        out += [
            _v("sensors.radar.state",          "standby"),
            _v("sensors.radar.range",          3.0 * 1852.0),
            _v("sensors.radar.targetsTracked", 0),
        ]

    # Fridge/freezer: thermostat sawtooth over the compressor's 2-min half-cycle
    # (pulls down while the fridge load is drawing, warms while it rests). The phase
    # is the compressor's own (it toggles on a timer from engine start, not on UTC
    # minutes), so the reading is continuous across each toggle (#24).
    phase = min(1.0, max(0.0, float(getattr(elec, "fridge_phase", 0.0))))
    compressor_on = elec.loads.get("fridge", 0.0) > 0.0
    fridge_c = 5.5 - 1.5 * phase if compressor_on else 4.0 + 1.5 * phase
    freezer_c = -18.0 - 1.0 * phase if compressor_on else -19.0 + 1.0 * phase
    out += [
        _v("environment.inside.refrigerator.temperature", fridge_c + 273.15),
        _v("environment.inside.freezer.temperature",      freezer_c + 273.15),
    ]

    # Shore power: unplugged. Even moored at a marina stop (#8) the sim lies at anchor
    # (anchor light on) and the battery model has no shore charging, so a live shore
    # supply would contradict it.
    out += [
        _v("electrical.shorePower.connected", False),
        _v("electrical.shorePower.voltage",   0.0),
        _v("electrical.shorePower.current",   0.0),
    ]
    return out


def _build_vessel_delta(nav: NavState, elec: ElecState, sys_: SystemsState,
                         lights: LightsState, wx: WeatherPoint, state: SimState,
                         utc_now: datetime, temps: dict,
                         next_wp: tuple[str, float, float] | None = None,
                         route_href: str = "", point_index: int = 0,
                         polars: Any = None, autopilot: Any = None,
                         closest_approach: tuple[float, float] | None = None,
                         current: tuple[float, float] | None = None,
                         prev_wp: tuple[str, float, float] | None = None,
                         engine_run_s: float | None = None,
                         oil_pressure_pa: float | None = None,
                         exhaust_temp_k: float | None = None,
                         starter_voltage: float | None = None,
                         starter_soc: float | None = None,
                         starter_current_a: float | None = None,
                         gnss_satellites: int | None = None,
                         gnss_hdop: float | None = None,
                         gnss_quality: str | None = None,
                         gnss_antenna_altitude_m: float | None = None,
                         gnss_position_jitter_deg: tuple[float, float] | None = None,
                         rate_of_turn_rad_s: float | None = None,
                         ais_target_ranges_m: list[float] | None = None) -> dict:
    ts = _ts(utc_now)
    engine_on = state == SimState.MOTORED
    genset_on = elec.genset_state == "running"

    # Volvo D4-55 propulsion: derive RPM and fuel from actual STW
    eng_rps  = engine_rpm(nav.stw_kts) / 60.0 if engine_on else 0.0
    fuel_L_h = engine_fuel_L_h(nav.stw_kts) if engine_on else 0.0

    load_entries = list(elec.loads.items())

    values = [
        # Navigation
        _v("navigation.position", {"latitude": nav.lat, "longitude": nav.lon}),
        _v("navigation.speedOverGround",      nav.sog_kts * 0.514444),
        _v("navigation.courseOverGroundTrue", math.radians(nav.cog_deg)),
        _v("navigation.headingTrue",          math.radians(nav.hdg_deg)),
        _v("navigation.speedThroughWater",    nav.stw_kts * 0.514444),
        _v("navigation.attitude.roll",        math.radians(nav.heel_deg)),
        _v("navigation.log",                  nav.log_nm * 1852),
        _v("navigation.state",                state.value),
        # Wind
        _v("environment.wind.angleApparent",  math.radians(nav.awa_deg)),
        _v("environment.wind.speedApparent",  nav.aws_kts * 0.514444),
        _v("environment.wind.angleTrueWater", math.radians(nav.twa_deg)),
        _v("environment.wind.speedTrue",      nav.tws_kts * 0.514444),
        # True wind DIRECTION (rel. true north) — the engine already tracks it as
        # nav.twd_deg; publish it so wind-shift history/queries have data (the
        # bundle previously had to derive it). Normalise to 0..2π.
        _v("environment.wind.directionTrue",  math.radians(nav.twd_deg % 360.0)),
        # Forecast gust ceiling (already m/s) — lets "gust event" vs steady TWS show.
        _v("environment.wind.gust",           wx.gust_ms),
        # Depth — nav.depth_m is depth below surface (D), from the GeoGrid.
        _v("environment.depth.belowSurface",    nav.depth_m),
        _v("environment.depth.belowKeel",       max(0.0, nav.depth_m - DRAFT_M)),
        _v("environment.depth.belowTransducer", max(0.0, nav.depth_m - TRANSDUCER_DEPTH_M)),
        # Sea water temp: stable, a touch cooler than 2 m air, plausible range.
        _v("environment.water.temperature",
           min(max(wx.temp_c - 1.5, 10.0), 28.0) + 273.15),
        _v("environment.water.swell.height",    wx.wave_height_m),
        _v("environment.water.swell.period",    wx.wave_period_s),
        _v("environment.water.swell.direction", math.radians(wx.wave_dir_deg)),
        _v("environment.outside.temperature",   wx.temp_c + 273.15),
        _v("environment.outside.pressure",      wx.pressure_pa),
        _v("environment.outside.humidity",      wx.humidity),
        # Temperatures
        _v("propulsion.main.coolantTemperature",         temps["engine_k"]),
        _v("propulsion.genset.coolantTemperature",       temps["genset_k"]),
        _v("environment.inside.waterHeater.temperature", temps["boiler_k"]),
        _v("environment.inside.saloon.temperature",      temps["saloon_k"]),
        _v("environment.inside.cabin.forwardDouble.temperature", temps["fwd_cabin_k"]),
        _v("environment.inside.cabin.portAft.temperature",       temps["port_aft_k"]),
        _v("environment.inside.cabin.starboardAft.temperature",  temps["stbd_aft_k"]),
        # Battery
        _v("electrical.batteries.house.voltage",            elec.voltage),
        _v("electrical.batteries.house.current",            elec.current_a),
        _v("electrical.batteries.house.stateOfCharge",      elec.soc),
        _v("electrical.batteries.house.temperature",        wx.temp_c + 2 + 273.15),
        _v("electrical.batteries.house.capacity.nominal",   BATTERY_WH_J),
        _v("electrical.batteries.house.capacity.remaining", elec.soc * BATTERY_WH_J),
        # Net house-bank power, +charging / −load (already computed by Electrical).
        _v("electrical.batteries.house.power",              elec.net_w),
        # Solar
        _v("electrical.solar.1.power",   elec.solar_w),
        _v("electrical.solar.1.current", elec.solar_w / max(elec.voltage, 1)),
        _v("electrical.solar.1.voltage", elec.voltage),
        # Alternator / genset / inverter
        _v("electrical.alternators.1.power",   elec.alternator_w),
        # Alternator output current (A) — 0 when the engine's off, ~100 A charging.
        # Lets a charging-fault diagnostic tell "engine running but not charging".
        _v("electrical.alternators.1.current", elec.alternator_w / max(elec.voltage, 1)),
        _v("electrical.chargers.genset.power", elec.genset_w),
        _v("electrical.inverter.1.state",      elec.inverter_state),
        _v("electrical.inverter.1.dc.power",   sum(elec.loads.values())),
        _v("electrical.inverter.1.ac.power",   sum(
            elec.loads.get(k, 0) for k in ("cooker", "boiler", "kettle", "coffeemaker"))),
        # Navigation lights (COLREGS)
        _v("electrical.switches.navLights.state",      lights.port_light or lights.starboard_light),
        _v("electrical.switches.portLight.state",      lights.port_light),
        _v("electrical.switches.starboardLight.state", lights.starboard_light),
        _v("electrical.switches.sternLight.state",     lights.stern_light),
        _v("electrical.switches.mastheadLight.state",  lights.masthead_light),
        _v("electrical.switches.steeringLight.state",  lights.masthead_light),  # alias
        _v("electrical.switches.anchorLight.state",    lights.anchor_light),
        # Additional lights
        _v("electrical.switches.deckLight.state",      lights.deck_light),
        # Cabin dimmers
        _v("electrical.switches.saloonLight.state",          lights.saloon_dimmer > 0),
        _v("electrical.switches.saloonLight.dimmer",         lights.saloon_dimmer),
        _v("electrical.switches.forwardCabinLight.state",    lights.forward_cabin_dimmer > 0),
        _v("electrical.switches.forwardCabinLight.dimmer",   lights.forward_cabin_dimmer),
        _v("electrical.switches.portAftCabinLight.state",    lights.port_aft_cabin_dimmer > 0),
        _v("electrical.switches.portAftCabinLight.dimmer",   lights.port_aft_cabin_dimmer),
        _v("electrical.switches.stbdAftCabinLight.state",    lights.stbd_aft_cabin_dimmer > 0),
        _v("electrical.switches.stbdAftCabinLight.dimmer",   lights.stbd_aft_cabin_dimmer),
        _v("electrical.switches.instrumentLight.dimmer",     lights.instrument_dimmer),
        # Pumps
        _v("electrical.switches.bilgePump.state",  sys_.bilge_pump),
        _v("electrical.switches.waterPump.state",  sys_.water_pump),
        # Propulsion — RPM and fuel derived from Volvo D4-55 model in navigator.py
        _v("propulsion.main.state",       "started" if engine_on else "stopped"),
        _v("propulsion.main.revolutions", eng_rps),
        _v("propulsion.genset.state",     elec.genset_state),
        _v("propulsion.genset.revolutions", elec.genset_rpm),
        # Tanks (0–1 fraction)
        _v("tanks.freshWater.0.currentLevel",  sys_.fw_tank_0),
        _v("tanks.freshWater.1.currentLevel",  sys_.fw_tank_1),
        _v("tanks.fuel.0.currentLevel",        sys_.fuel_tank_0),
        _v("tanks.fuel.1.currentLevel",        sys_.fuel_tank_1),
        _v("tanks.blackWater.0.currentLevel",  sys_.bw_tank_0),
        _v("tanks.blackWater.1.currentLevel",  sys_.bw_tank_1),
        _v("tanks.blackWater.2.currentLevel",  sys_.bw_tank_2),
        # Fuel consumption (L/h → L/s → m³/s: ÷3600÷1000)
        _v("propulsion.fuel.0.consumption", fuel_L_h / 3600 / 1000 if engine_on else 0.0),
        _v("propulsion.fuel.1.consumption", (2.0 / 3600 / 1000) if genset_on else 0.0),
        # Standard main-engine fuel-rate path (same value as fuel.0.consumption);
        # the rate consumers query directly. Core signal for motoring-vs-sailing analysis.
        _v("propulsion.main.fuel.rate", fuel_L_h / 3600 / 1000 if engine_on else 0.0),
    ]

    # Loads — built outside the list literal to avoid walrus-operator issues
    for k, vv in load_entries:
        values.append(_v(f"electrical.loads.{k}.power", vv))
    for k, vv in load_entries:
        values.append(_v(f"electrical.loads.{k}.state", "on" if vv > 0 else "off"))

    # Engine hours — cumulative engine-on seconds from the persisted HourMeter
    # (only when the caller supplies it; older call sites omit it).
    if engine_run_s is not None:
        values.append(_v("propulsion.main.runTime", float(engine_run_s)))

    # ── Phase-3 diagnostic signals ── each emitted only when the caller supplies
    # it (None => omitted), exactly like runTime, so existing call sites/tests
    # are unaffected. Values are already SI from the engine models.
    if oil_pressure_pa is not None:
        values.append(_v("propulsion.main.oilPressure", float(oil_pressure_pa)))
    if exhaust_temp_k is not None:
        values.append(_v("propulsion.main.exhaustTemperature", float(exhaust_temp_k)))
    if starter_voltage is not None:
        values.append(_v("electrical.batteries.starter.voltage", float(starter_voltage)))
    if starter_soc is not None:
        values.append(_v("electrical.batteries.starter.stateOfCharge", float(starter_soc)))
    if starter_current_a is not None:
        values.append(_v("electrical.batteries.starter.current", float(starter_current_a)))
    if gnss_satellites is not None:
        values.append(_v("navigation.gnss.satellites", int(gnss_satellites)))
    if gnss_hdop is not None:
        values.append(_v("navigation.gnss.horizontalDilution", float(gnss_hdop)))
    if gnss_quality is not None:
        values.append(_v("navigation.gnss.methodQuality", gnss_quality))
    if gnss_antenna_altitude_m is not None:
        values.append(_v("navigation.gnss.antennaAltitude", float(gnss_antenna_altitude_m)))
    if rate_of_turn_rad_s is not None:
        values.append(_v("navigation.rateOfTurn", float(rate_of_turn_rad_s)))
    # gps_degraded adds position jitter: re-emit navigation.position with the
    # (lat,lon) offset applied so the reported fix wanders without corrupting
    # the boat's dead-reckoned physics state.
    if gnss_position_jitter_deg is not None:
        lat_j, lon_j = gnss_position_jitter_deg
        values.append(_v("navigation.position",
                         {"latitude": nav.lat + lat_j, "longitude": nav.lon + lon_j}))

    # Course — legacy v1 rhumbline legs (distance/bearing/CTS/XTE) computed from
    # the sim's own route state. The v2 Course API (put_active_route +
    # @signalk/course-provider) publishes navigation.course.calcValues.*, which
    # the firmware does not subscribe to; it reads navigation.courseRhumbline.*.
    # Emitted only while a next waypoint is active (route_href/point_index are
    # retained for call-site compatibility).
    values.extend(_course_values(nav.lat, nav.lon, prev_wp, next_wp))

    # Performance — derived from the sim polar at the CURRENT true wind. Emitted
    # in SI (speeds m/s, angles radians) so the bundle's native reader
    # (sailing/polars.py::_read_native_performance) can report source="signalk".
    #   polarSpeed       = polar boat speed at (current TWS, |TWA|)         m/s
    #   velocityMadeGood = actual STW * cos(TWA); +upwind / −downwind       m/s
    #   beatAngle/gybeAngle = polar VMG-optimal upwind/downwind TWAs        rad
    #   targetAngle      = beat (|TWA|<90) else gybe, on the current tack   rad
    #   polarSpeedRatio  = actual STW / polarSpeed (guarded)               ratio
    if polars is not None:
        abs_twa = abs(nav.twa_deg)
        polar_speed_kts = polars.polar_speed(nav.tws_kts, abs_twa)
        beat_deg, gybe_deg = polars.beat_gybe_angles(nav.tws_kts)
        vmg_kts = nav.stw_kts * math.cos(math.radians(nav.twa_deg))
        target_deg = beat_deg if abs_twa < 90 else gybe_deg
        # Sign target/beat/gybe to the current tack (TWA sign) so it points to
        # the same side the boat is on (SignalK convention: +stbd, −port).
        tack_sign = -1.0 if nav.twa_deg < 0 else 1.0
        target_speed_kts = polars.polar_speed(nav.tws_kts, target_deg)
        values.append(_v("performance.velocityMadeGood", vmg_kts * 0.514444))
        values.append(_v("performance.polarSpeed",       polar_speed_kts * 0.514444))
        # VMG-optimal boat speed at the target TWA — the speed the helm should hit;
        # pairs with the already-emitted performance.targetAngle.
        values.append(_v("performance.targetSpeed",      target_speed_kts * 0.514444))
        # Sail-POTENTIAL VMG toward the active mark (the speed we'd make good toward
        # it sailing optimally) — distinct from the SignalK-standard *actual* VMG.
        # Lay the mark directly when its bearing-vs-wind angle is inside [beat,gybe];
        # otherwise sail the beat/gybe angle and project onto the mark. Lets the
        # diagnostics "motoring when sailable" rule compare sail-potential vs engine SOG.
        if next_wp is not None:
            _, _nlat, _nlon = next_wp
            _off = abs((great_circle_bearing(nav.lat, nav.lon, _nlat, _nlon)
                        - nav.twd_deg + 180.0) % 360.0 - 180.0)  # 0=dead upwind,180=dead down
            if _off < beat_deg:
                _vmg_wp = (polars.polar_speed(nav.tws_kts, beat_deg)
                          * math.cos(math.radians(beat_deg - _off)))
            elif _off > gybe_deg:
                _vmg_wp = (polars.polar_speed(nav.tws_kts, gybe_deg)
                          * math.cos(math.radians(_off - gybe_deg)))
            else:
                _vmg_wp = polars.polar_speed(nav.tws_kts, _off)
            values.append(_v("performance.targetVmgToWaypoint", max(0.0, _vmg_wp) * 0.514444))
        values.append(_v("performance.targetAngle",      math.radians(target_deg) * tack_sign))
        values.append(_v("performance.beatAngle",        math.radians(beat_deg) * tack_sign))
        values.append(_v("performance.gybeAngle",        math.radians(gybe_deg) * tack_sign))
        if polar_speed_kts > 1e-6:
            values.append(_v("performance.polarSpeedRatio",
                             nav.stw_kts / polar_speed_kts))

    variation_deg = _magnetic_variation_deg(nav.lat, nav.lon)
    if autopilot is not None:
        values.extend(_autopilot_values(autopilot, nav.hdg_deg, variation_deg))

    # Compass, AIS transponder, VHF/DSC, radar, fridge/freezer, shore power.
    values.extend(_equipment_values(nav, elec, state, utc_now, variation_deg,
                                    ais_target_ranges_m, gnss_quality))

    # navigation.closestApproach.* — sim convention (no SK standard).
    # Bearing (radians, true) and distance (metres) to the nearest AIS contact.
    # Omitted entirely when there are no contacts.
    if closest_approach is not None:
        bearing_rad, dist_m = closest_approach
        values.append(_v("navigation.closestApproach.bearingTrue", bearing_rad))
        values.append(_v("navigation.closestApproach.distance",    dist_m))

    # environment.current.* — modelled tidal current (reported/observed value).
    # Omitted entirely when current=None so callers/tests that don't supply it
    # are unaffected.
    if current is not None:
        set_rad, drift_ms = current
        values.append(_v("environment.current.setTrue", set_rad))
        values.append(_v("environment.current.drift",   drift_ms))

    return {
        "context": "vessels.self",
        "updates": [{"$source": "simulator.py", "timestamp": ts, "values": values}],
    }


def _build_meta_delta(path: str, meta: dict, utc_now: datetime) -> dict:
    """A SignalK delta that sets a path's metadata (units/description/source...).
    SignalK ingests meta via deltas (updates[].meta), not REST PUT to /meta."""
    return {
        "context": "vessels.self",
        "updates": [{
            "$source": "simulator.py",
            "timestamp": _ts(utc_now),
            "meta": [{"path": path, "value": meta}],
        }],
    }


def _build_ais_delta(mmsi: str, lat: float, lon: float,
                     cog_deg: float, sog_kts: float,
                     name: str, ship_type: int) -> dict:
    return {
        "context": f"vessels.urn:mrn:imo:mmsi:{mmsi}",
        "updates": [{
            "$source": "ais_relay",
            "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "values": [
                _v("navigation.position", {"latitude": lat, "longitude": lon}),
                _v("navigation.courseOverGroundTrue", math.radians(cog_deg)),
                _v("navigation.speedOverGround",      sog_kts * 0.514444),
                # AIS targets without a transmitted true heading conventionally
                # fall back to COG as the heading approximation.
                _v("navigation.headingTrue", math.radians(cog_deg)),
                # Standard SignalK vessel name (top-level field).
                _v("name", name),
                # Standard SignalK ship type (design.aisShipType shape).
                _v("design.aisShipType", {"id": ship_type}),
            ],
        }],
    }


class SignalKWriter:
    def __init__(self, host: str, port: int) -> None:
        self._host  = host
        self._port  = port
        # Any: the concrete websockets connection type varies by version/path
        # (sync context-manager `connect` object vs. the awaited ClientConnection);
        # non-strict start for SIM-3, tighten once the rest of the codebase is typed.
        self._ws: Any = None
        self._token: str | None = None
        self._credentials: tuple[str, str] | None = None
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=60)  # ~60s buffer

    async def login(self) -> str:
        """Fetch a fresh token with the credentials given to connect(). SignalK
        tokens expire (1 day by default), so this runs again on a 401."""
        import httpx  # type: ignore[import]

        # SIM-2: was a blocking urllib.request.urlopen() call inside this
        # coroutine, which froze the event loop for up to 10s. httpx.AsyncClient
        # keeps this non-blocking, matching the rest of the codebase (e.g.
        # geogrid.py uses asyncio.to_thread, get_self_position() below uses
        # httpx.AsyncClient directly).
        assert self._credentials is not None, "connect() must be called first"
        username, password = self._credentials
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"http://{self._host}:{self._port}/signalk/v1/auth/login",
                json={"username": username, "password": password},
                timeout=10,
            )
            r.raise_for_status()
            token: str = r.json()["token"]
        self._token = token
        return token

    async def connect(self, username: str, password: str) -> None:
        self._credentials = (username, password)
        await self.login()
        uri = (f"ws://{self._host}:{self._port}/signalk/v1/stream"
               f"?subscribe=none&token={self._token}")
        self._ws = await websockets.connect(uri)
        await self._ws.recv()  # consume hello

    @property
    def token(self) -> str | None:
        return self._token

    async def get_self_position(self) -> tuple[float, float] | None:
        """Read navigation.position from SK so the sim can resume where it left
        off after a restart. Returns (lat, lon), or None if SK has no position
        yet (fresh server) or the read fails — caller then starts at the origin."""
        import httpx  # type: ignore[import]

        url = (f"http://{self._host}:{self._port}"
               f"/signalk/v1/api/vessels/self/navigation/position")
        try:
            async with httpx.AsyncClient() as client:
                r = await client.get(
                    url, headers={"Authorization": f"JWT {self._token}"}, timeout=8)
                r.raise_for_status()
                data = r.json()
        except Exception as exc:
            print(f"[writer] position read failed (fresh start): {exc!r}", flush=True)  # noqa: T201
            return None
        val = data.get("value", data) if isinstance(data, dict) else None
        if not isinstance(val, dict):
            return None
        lat, lon = val.get("latitude"), val.get("longitude")
        if lat is None or lon is None:
            return None
        return float(lat), float(lon)

    async def send_vessel_delta(self, nav: NavState, elec: ElecState,
                                 sys_: SystemsState, lights: LightsState,
                                 wx: WeatherPoint, state: SimState,
                                 utc_now: datetime, temps: dict,
                                 next_wp: tuple[str, float, float] | None = None,
                                 route_href: str = "", point_index: int = 0,
                                 polars: Any = None, autopilot: Any = None,
                                 closest_approach: tuple[float, float] | None = None,
                                 current: tuple[float, float] | None = None,
                                 prev_wp: tuple[str, float, float] | None = None,
                                 engine_run_s: float | None = None,
                                 oil_pressure_pa: float | None = None,
                                 exhaust_temp_k: float | None = None,
                                 starter_voltage: float | None = None,
                                 starter_soc: float | None = None,
                                 starter_current_a: float | None = None,
                                 gnss_satellites: int | None = None,
                                 gnss_hdop: float | None = None,
                                 gnss_quality: str | None = None,
                                 gnss_antenna_altitude_m: float | None = None,
                                 gnss_position_jitter_deg: tuple[float, float] | None = None,
                                 rate_of_turn_rad_s: float | None = None,
                                 ais_target_ranges_m: list[float] | None = None) -> None:
        delta = _build_vessel_delta(nav, elec, sys_, lights, wx, state, utc_now, temps,
                                    next_wp, route_href, point_index, polars, autopilot,
                                    closest_approach, current, prev_wp, engine_run_s,
                                    oil_pressure_pa=oil_pressure_pa,
                                    exhaust_temp_k=exhaust_temp_k,
                                    starter_voltage=starter_voltage,
                                    starter_soc=starter_soc,
                                    starter_current_a=starter_current_a,
                                    gnss_satellites=gnss_satellites,
                                    gnss_hdop=gnss_hdop,
                                    gnss_quality=gnss_quality,
                                    gnss_antenna_altitude_m=gnss_antenna_altitude_m,
                                    gnss_position_jitter_deg=gnss_position_jitter_deg,
                                    rate_of_turn_rad_s=rate_of_turn_rad_s,
                                    ais_target_ranges_m=ais_target_ranges_m)
        # drop on full: sim_loop must never block on the queue
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(json.dumps(delta))

    async def enqueue_ais(self, mmsi: str, lat: float, lon: float,
                           cog_deg: float, sog_kts: float,
                           name: str, ship_type: int) -> None:
        delta = _build_ais_delta(mmsi, lat, lon, cog_deg, sog_kts, name, ship_type)
        if not self._queue.full():
            await self._queue.put(json.dumps(delta))

    async def _reconnect_ws(self, label: str = "reconnected") -> None:
        """Re-establish the WebSocket connection using the stored token, logging in
        again if SignalK rejects it."""
        await self.close()
        while True:
            candidate = None
            try:
                uri = (f"ws://{self._host}:{self._port}/signalk/v1/stream"
                       f"?subscribe=none&token={self._token}")
                candidate = await websockets.connect(uri)
                await asyncio.wait_for(candidate.recv(), timeout=10)
                self._ws = candidate
                # Telemetry buffered during an outage describes old boat states.
                # Resume with the next live tick instead of replaying that history.
                while not self._queue.empty():
                    self._queue.get_nowait()
                print(f"[writer] WS {label}", flush=True)  # noqa: T201
                return
            except asyncio.CancelledError:
                if candidate is not None:
                    await candidate.close()
                raise
            except Exception as exc:
                if candidate is not None:
                    await candidate.close()
                print(f"[writer] WS connect failed: {exc!r}, retrying in 5s", flush=True)  # noqa: T201
                if is_unauthorized(exc):
                    try:
                        await self.login()
                        print("[writer] logged in again", flush=True)  # noqa: T201
                    except Exception as login_exc:
                        print(f"[writer] login failed: {login_exc!r}", flush=True)  # noqa: T201
                await asyncio.sleep(5)

    async def _put(self, url: str, body: dict) -> Any:
        """Authenticated REST PUT; on 401 log in again and retry once."""
        import httpx  # type: ignore[import]

        async with httpx.AsyncClient() as client:
            r = await client.put(
                url, json=body, headers={"Authorization": f"JWT {self._token}"}, timeout=10)
            if r.status_code == 401:
                await self.login()
                r = await client.put(
                    url, json=body, headers={"Authorization": f"JWT {self._token}"}, timeout=10)
        return r

    async def flush_loop(self) -> None:
        """Run forever — drain queue and send to SK WS, reconnecting on drop."""
        while True:
            msg = await self._queue.get()
            if self._ws is None:
                continue  # drop message, reconnect already in progress
            try:
                await self._ws.send(msg)
            except Exception as exc:
                print(f"[writer] WS send failed: {exc!r}, reconnecting…", flush=True)  # noqa: T201
                await self._reconnect_ws(label="reconnected")

    def _meta_url(self, path: str) -> str:
        return (f"http://{self._host}:{self._port}/signalk/v1/api"
                f"/vessels/self/{path.replace('.', '/')}/meta")

    async def send_all_metadata(self, extra_load_names: list[str] | None = None) -> None:
        """One-shot: PUT SignalK metadata for every published path. Best-effort.

        NOTE: on the embedded board, blasting ~90 PUTs at once (even at low
        concurrency) can stall SK's Node.js event loop and drop the WebSocket.
        Prefer metadata_loop() for the running sim; this stays for tooling."""
        import httpx  # type: ignore[import]

        items = _metadata_items(extra_load_names)
        sem = asyncio.Semaphore(2)
        headers = {"Authorization": f"JWT {self._token}"}

        async def _put(client: Any, path: str, meta: dict) -> None:
            async with sem:
                try:
                    await client.put(self._meta_url(path), json=meta, headers=headers, timeout=5)
                except Exception as exc:
                    print(f"[writer] meta PUT {path}: {exc!r}", flush=True)  # noqa: T201

        async with httpx.AsyncClient() as client:
            await asyncio.gather(*(_put(client, p, m) for p, m in items))

    async def metadata_loop(self, extra_load_names: list[str] | None = None,
                            interval: float = 2.0) -> None:
        """Trickle metadata in the background: enqueue ONE meta delta every
        `interval` seconds, cycling through all paths forever.

        Goes through the same queue/WebSocket as the data deltas (only flush_loop
        owns the socket), so it's gentle — one tiny update at a time, never a
        burst — and self-healing: it keeps re-asserting metadata, so a SignalK
        restart is recovered within one cycle. Run as a concurrent task."""
        items = _metadata_items(extra_load_names)
        if not items:
            return
        print(f"[writer] metadata trickle: {len(items)} records, "  # noqa: T201
             f"1 per {interval:g}s (delta)", flush=True)
        i = 0
        while True:
            path, meta = items[i % len(items)]
            i += 1
            delta = _build_meta_delta(path, meta, datetime.now(UTC))
            # never block; the value deltas take priority
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(json.dumps(delta))
            await asyncio.sleep(interval)

    async def put_route_resource(self, route_uuid: str, geojson: dict) -> None:
        # Resources API is v2 in signalk-server 2.x; the v1 path falls through to
        # the generic data-PUT handler ("input is missing a value").
        r = await self._put(
            f"http://{self._host}:{self._port}/signalk/v2/api/resources/routes/{route_uuid}",
            geojson)
        if r.status_code >= 300:
            print(f"[writer] put_route_resource {r.status_code}: {r.text[:200]}", flush=True)  # noqa: T201

    async def put_active_route(self, route_uuid: str,
                                waypoint_index: int) -> None:
        """Activate a route via the v2 Course API. The Course API + the enabled
        @signalk/course-provider plugin then compute navigation.course.* incl.
        calcValues.crossTrackError from vessel position vs the active leg."""
        await self._put(
            f"http://{self._host}:{self._port}"
            f"/signalk/v2/api/vessels/self/navigation/course/activeRoute",
            {"href": f"/resources/routes/{route_uuid}", "pointIndex": waypoint_index})

    async def advance_active_point(self, steps: int = 1) -> None:
        """Advance the active route's current leg by `steps` (v2 Course API)."""
        await self._put(
            f"http://{self._host}:{self._port}"
            f"/signalk/v2/api/vessels/self/navigation/course/activeRoute/nextPoint",
            {"value": steps})

    async def close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            await ws.close()
