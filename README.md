<div align="center">

# Atlas

**A voice-first Windows computer-use agent with wake-word detection, live speech transcription, UI Automation, vision fallback, and a frosted liquid-glass overlay.**

[![Platform](https://img.shields.io/badge/Platform-Windows_Desktop-0078D4?logo=windows&logoColor=white)](#architecture-overview)
[![Python](https://img.shields.io/badge/Python-PySide6_%2B_Win32-3776AB?logo=python&logoColor=white)](#project-structure)
[![AI](https://img.shields.io/badge/Models-Gemini_Vision_%2B_Live_STT-4285F4?logo=google&logoColor=white)](#agent--pipeline-model)
[![Voice](https://img.shields.io/badge/Voice-Sherpa--ONNX_KWS-0F9D58)](#key-features)

</div>

---

## Overview

**Atlas** is a native Windows desktop AI assistant and computer-use agent built in Python with PySide6, Win32 APIs, and local/cloud multimodal speech and vision pipelines.

Designed for **low-latency hands-free control and minimal visual footprint**, Atlas lives as a top-center frosted liquid-glass bar that stays out of screen captures (`SetWindowDisplayAffinity`) and listens continuously for wake phrases via local Sherpa-ONNX keyword spotting. Once triggered, it streams live speech-to-text, inspects the active Windows UI Automation (UIA) accessibility tree first for fast text-only execution, and seamlessly escalates to screen-capture vision with animated cursor flights and click-through overlays when visual grounding is needed.

---

## Key Features

- **Hands-Free Wake-Word & Push-to-Talk:** Runs a continuous microphone pipeline (`ContinuousMic`) with local Sherpa-ONNX keyword spotting (`KWS`) and live streaming speech-to-text transcription.
- **UIA-First Execution with Vision Escalation:** Queries the Windows UI Automation accessibility tree (`screen/uia.py`) on the first turn for near-instant, low-token desktop actions, escalating to full-screen capture (`screen/capture.py`) with Set-of-Mark annotations (`screen/marks.py`) only when visual inspection is required.
- **Streaming Line-Command Agent Loop:** Parses and executes structured single-line desktop commands (`agent/commands.py`, `agent/loop.py`) over a persistent warm GUI runner (`agent/runner.py`) without subprocess startup overhead.
- **Frosted Liquid-Glass UI & Animated Drop Cursor:** Renders a spring-animated top-center Atlas bar (`ui/atlas.py`), connected reply bubbles (`ui/reply.py`), and a full-screen click-through overlay (`ui/overlay.py`) that animates smooth cursor flights while hiding the system pointer during injection.
- **Capture-Excluded & Single-Instance Win32 Integration:** Uses Win32 `ctypes` helpers (`core/win32.py`) for per-monitor DPI awareness, click-through hit-testing (`WS_EX_TRANSPARENT`), capture exclusion, and automatic replacement of prior instances.

---

## Architecture Overview

The system connects continuous audio capture, the multimodal Gemini provider layer, Windows UIA/screen sensing, input injection, and the PySide6 overlay:

```mermaid
flowchart LR
    subgraph Audio ["Audio & Voice Pipeline"]
        Mic["ContinuousMic<br/>(Audio Stream)"]
        KWS["Wake Spotter<br/>(Sherpa-ONNX KWS)"]
        STT["Live STT<br/>(Gemini Transcribe Live)"]
    end

    subgraph Brain ["Agent & Provider Layer"]
        Session["AgentSession<br/>(State & Turn Manager)"]
        Loop["Execution Loop<br/>(UIA-First -> Vision)"]
        Provider["Gemini Client<br/>(UIA Text & Vision Models)"]
    end

    subgraph System ["Windows Sensing & Control"]
        UIA["UIA Tree & Marks<br/>(Accessibility + Capture)"]
        Input["Input Injector<br/>(Mouse, Keyboard & Cursor)"]
        UI["PySide6 Overlay<br/>(Atlas Bar, Replies & Flight)"]
    end

    Mic -->|"Audio Frames"| KWS
    KWS -->|"Wake Trigger"| Session
    Mic -->|"Streaming Audio"| STT
    STT -->|"Transcript"| Session
    Session <-->|"Turn Loop"| Loop
    Loop <-->|"Commands & State"| Provider
    Loop -->|"Read Tree / Capture"| UIA
    Loop -->|"Click / Type / Hotkey"| Input
    Session -->|"Status & Replies"| UI
    Input -->|"Flight Coordinates"| UI
```

### Engineering Highlights

- **Per-Turn Screen Change Gating (`project/src/screen/gate.py`):** Uses pure-Pillow screen change detection and a frame ring buffer (`screen/ring.py`) to avoid redundant captures and confirm when UI transitions settle.
- **Modular Provider Abstraction (`project/src/providers/`):** Decouples the agent loop from model-specific clients via `base.py` and `registry.py`, with environment-driven model selection (`ATLAS_GEMINI_AGENT_MODEL`, `ATLAS_GEMINI_UIA_MODEL`, `ATLAS_GEMINI_STT_MODEL`).
- **Non-Blocking Warm GUI Runner (`project/src/agent/runner.py`):** Keeps a persistent in-process event loop thread alive so voice turns, screen sensing, and UI animations never block the Qt main thread.

---

## Agent & Pipeline Model

| Layer | Implementation | Purpose |
| :--- | :--- | :--- |
| **Wake Detection** | Local `sherpa-onnx` KWS (`core/wake.py`) | Always-on, zero-cost local wake-word spotting |
| **Speech-to-Text** | Streaming Gemini Live STT (`providers/gemini/live.py`) | Low-latency voice command transcription |
| **Desktop Sensing** | Windows UIA (`screen/uia.py`) + Capture/Marks (`screen/capture.py`) | Fast text-only DOM control with visual fallback |
| **Input Injection** | Win32 `SendInput` (`input/inject.py`) + Cursor Hiding (`ui/cursor.py`) | Reliable pointer/keyboard automation with animated flight |
| **Overlay & UI** | PySide6 (`ui/atlas.py`, `ui/reply.py`, `ui/overlay.py`) | Capture-excluded frosted glass bar, reply cards, and drop cursor |

---

## Project Structure

```text
Atlas/
├── .gitignore                                              # Ignored virtualenvs, .env secrets, local models, and runtime logs
├── README.md                                               # Project documentation and architectural reference
└── project/                                                # Core application workspace
    ├── requirements.txt                                    # Python package dependencies
    └── src/                                              # Atlas Python application package
        ├── main.py                                         # Entry point, environment bootstrap, and crash logging
        ├── agent/                                          # Agent orchestration and command execution
        │   ├── commands.py                                 # Line-command grammar and streaming parser
        │   ├── loop.py                                     # Windows computer-use execution loop
        │   ├── prompt.py                                   # Prompt loader and hot-reload cache
        │   ├── runner.py                                   # Persistent warm in-process GUI runner
        │   └── session.py                                  # Voice session, wake loop, PTT, and reply sanitization
        ├── core/                                           # Runtime configuration and OS primitives
        │   ├── config.py                                   # Runtime configuration defaults
        │   ├── env.py                                      # .env loader and Gemini model resolution
        │   ├── logger.py                                   # Timestamped flow event logger
        │   ├── mic.py                                      # Continuous microphone capture with watchdog
        │   ├── wake.py                                     # Local Sherpa-ONNX keyword spotter
        │   └── win32.py                                    # DPI awareness, capture exclusion, click-through, and PID management
        ├── input/                                          # Desktop input automation
        │   └── inject.py                                   # Win32 mouse, keyboard, and hotkey injection
        ├── prompts/                                        # System prompt templates
        │   ├── agent.md                                    # Core computer-use agent instructions
        │   └── summary.md                                  # Turn and context summarization prompt
        ├── providers/                                      # Model provider abstraction
        │   ├── base.py                                     # Abstract provider interface
        │   ├── registry.py                                 # Provider registration and lookup
        │   └── gemini/                                     # Gemini API integration
        │       ├── client.py                               # Multimodal UIA & Vision Gemini client
        │       └── live.py                                 # Live streaming speech-to-text client
        ├── screen/                                         # Screen capture and accessibility sensing
        │   ├── backend.py                                  # Capture backend selection
        │   ├── capture.py                                  # Threaded screen capture loop
        │   ├── display.py                                  # Multi-monitor geometry helpers
        │   ├── gate.py                                     # Pure-Pillow screen change detection
        │   ├── marks.py                                    # Visual Set-of-Mark annotation renderer
        │   ├── ring.py                                     # Frame ring buffer
        │   └── uia.py                                      # Windows UI Automation tree extractor
        └── ui/                                             # PySide6 frosted-glass UI and overlays
            ├── atlas.py                                    # Top-center Dynamic Atlas widget and Qt entrypoint
            ├── cursor.py                                   # System cursor hide/restore controller
            ├── motion.py                                   # Spring physics and cursor flight interpolation
            ├── overlay.py                                  # Full-screen click-through animated drop cursor overlay
            └── reply.py                                    # Connected frosted-glass reply bubbles
```
