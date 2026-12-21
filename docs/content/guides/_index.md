---
title: "Guides"
description: "How to send commands, handle stops and errors, tell servers apart and use the example programs with linuxcnc-grpc."
weight: 20
bookFlatSection: true
---

Guides to writing a client for linuxcnc-grpc, the example programs and answers to common questions.

- [Sending commands and waiting](commands.md): what the answers of `SendCommand` and `WaitComplete` mean.
- [Stops go first](stops.md): which commands only stop something, and how the server sends them ahead of the rest.
- [Errors and reasons](errors.md): the gRPC status codes the server answers with, and the reasons it adds.
- [Error messages and the GUI](error-messages.md): why each LinuxCNC error message reaches either the GUI or the server, never both.
- [Telling servers and connections apart](identity.md): what to do when command serials and error sequence numbers start again.
- [Examples guide](examples.md): the six example programs, in Python, Go, Node.js and Rust.
- [Monitor a job and send alerts](job-monitor.md): `job_monitor.py`, which watches one machine and reports on its jobs.
- [Log HAL values to CSV and Prometheus](hal-logging.md): `hal_logger.py`, which records chosen HAL values as they change.
- [Use cases](use-cases.md): what you can build on the server, and the RPCs each case uses.
- [FAQ](faq.md): short answers, starting with whether the server is safe on a network.
