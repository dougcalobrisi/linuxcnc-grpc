//! Integration tests for LinuxCNC gRPC Rust client.
//!
//! These tests connect to a Python mock server for cross-language validation.

use std::process::{Child, Command, Stdio};
use std::io::{BufRead, BufReader};
use std::time::Duration;

use linuxcnc_grpc::linuxcnc::{
    linux_cnc_service_client::LinuxCncServiceClient,
    GetStatusRequest, LinuxCncCommand, WaitCompleteRequest, StreamStatusRequest,
    GetServerInfoRequest,
    StateCommand, MdiCommand, JogCommand, HomeCommand,
    TaskMode, TaskState, ExecState, RcsStatus, JogType,
};
use linuxcnc_grpc::hal::{
    hal_service_client::HalServiceClient,
    GetSystemStatusRequest, QueryPinsCommand, QuerySignalsCommand,
    QueryParamsCommand, QueryComponentsCommand, GetValueCommand,
    HalStreamStatusRequest, HalType,
};
use tonic::Streaming;
use futures_util::StreamExt;
use serial_test::serial;

struct MockServer {
    process: Child,
    // The port the mock server bound, read from its READY line: it is
    // started with port 0, so runs of this suite at the same time cannot
    // meet each other's mock.
    port: u16,
}

impl MockServer {
    fn start() -> Result<Self, Box<dyn std::error::Error>> {
        let mut process = Command::new("python3")
            .args(["../../tests/mock_server.py", "--port", "0"])
            .current_dir(env!("CARGO_MANIFEST_DIR"))
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()?;

        // Wait for ready signal
        let stdout = process.stdout.take().expect("mock server stdout not available");
        let reader = BufReader::new(stdout);

        for line in reader.lines() {
            let line = line?;
            if let Some(port_text) = line.strip_prefix("READY:") {
                let port: u16 = port_text.trim().parse()?;
                return Ok(MockServer { process, port });
            }
        }

        // The mock ended (or closed its output) without saying it was
        // ready: a failure, never a server to dial.
        let _ = process.kill();
        let _ = process.wait();
        Err("the mock server ended without a READY:<port> line".into())
    }

    fn address(&self) -> String {
        format!("http://localhost:{}", self.port)
    }
}

impl Drop for MockServer {
    fn drop(&mut self) {
        let _ = self.process.kill();
        let _ = self.process.wait();
    }
}

// =============================================================================
// LinuxCNC Service Tests
// =============================================================================

#[tokio::test]
#[serial]
async fn test_get_status() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = LinuxCncServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let response = client
        .get_status(GetStatusRequest {})
        .await
        .expect("GetStatus failed");
    let status = response.into_inner();

    // Verify task status
    assert_eq!(status.task.as_ref().expect("task status missing").task_mode, TaskMode::ModeManual as i32);
    assert_eq!(status.task.as_ref().expect("task status missing").task_state, TaskState::StateOn as i32);
    assert_eq!(status.task.as_ref().expect("task status missing").exec_state, ExecState::ExecDone as i32);
    assert_eq!(status.task.as_ref().expect("task status missing").echo_serial_number, 1234);

    // Verify trajectory
    let trajectory = status.trajectory.as_ref().expect("trajectory status missing");
    assert_eq!(trajectory.joints, 3);
    assert!(trajectory.enabled);

    // Verify position
    let position = status.position.as_ref().expect("position status missing");
    let actual = position.actual_position.as_ref().expect("actual position missing");
    assert_eq!(actual.x, 1.0);
    assert_eq!(actual.y, 2.0);
    assert_eq!(actual.z, 3.0);

    // Verify joints
    assert_eq!(status.joints.len(), 3);
    for joint in &status.joints {
        assert!(joint.homed);
        assert!(joint.enabled);
    }

    // Verify tool
    assert_eq!(status.tool.as_ref().expect("tool status missing").tool_in_spindle, 1);
}

#[tokio::test]
#[serial]
async fn test_send_command_state() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = LinuxCncServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let command = LinuxCncCommand {
        timestamp: 0,
        serial: 100,
        command: Some(linuxcnc_grpc::linuxcnc::linux_cnc_command::Command::State(
            StateCommand {
                state: TaskState::StateOn as i32,
            },
        )),
    };

    let response = client
        .send_command(command)
        .await
        .expect("SendCommand failed");
    let resp = response.into_inner();

    assert_eq!(resp.serial, 100);
    assert_eq!(resp.status, RcsStatus::RcsDone as i32);
}

#[tokio::test]
#[serial]
async fn test_send_command_mdi() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = LinuxCncServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let command = LinuxCncCommand {
        timestamp: 0,
        serial: 101,
        command: Some(linuxcnc_grpc::linuxcnc::linux_cnc_command::Command::Mdi(
            MdiCommand {
                command: "G0 X10 Y10".to_string(),
            },
        )),
    };

    let response = client
        .send_command(command)
        .await
        .expect("SendCommand failed");
    let resp = response.into_inner();

    assert_eq!(resp.serial, 101);
    assert_eq!(resp.status, RcsStatus::RcsDone as i32);
    let linuxcnc_serial = resp.linuxcnc_serial.expect("linuxcnc_serial should be set");
    assert_ne!(linuxcnc_serial, resp.serial);
}

#[tokio::test]
#[serial]
async fn test_send_command_reports_acknowledged() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = LinuxCncServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let command = LinuxCncCommand {
        timestamp: 0,
        serial: 103,
        command: Some(linuxcnc_grpc::linuxcnc::linux_cnc_command::Command::Mdi(
            MdiCommand {
                command: "G0 X1".to_string(),
            },
        )),
    };

    let resp = client
        .send_command(command)
        .await
        .expect("SendCommand failed")
        .into_inner();

    assert_eq!(resp.status, RcsStatus::RcsDone as i32);
    assert_eq!(resp.acknowledged, Some(true));
    assert!(!resp.not_sent);
    assert_eq!(resp.connection_id, "mock-instance-1");
}

#[tokio::test]
#[serial]
async fn test_send_command_answers_a_stop_like_any_command() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = LinuxCncServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let command = LinuxCncCommand {
        timestamp: 0,
        serial: 105,
        command: Some(linuxcnc_grpc::linuxcnc::linux_cnc_command::Command::State(
            StateCommand {
                state: TaskState::StateEstop as i32,
            },
        )),
    };

    let resp = client
        .send_command(command)
        .await
        .expect("SendCommand failed")
        .into_inner();

    assert_eq!(resp.status, RcsStatus::RcsDone as i32);
    // The mock's LinuxCNC takes every command at once.
    assert_eq!(resp.acknowledged, Some(true));
}

#[tokio::test]
#[serial]
async fn test_send_command_marks_a_refused_command_not_sent() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = LinuxCncServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    // The mock machine has three joints, so joint 3 is refused before
    // anything is sent.
    let command = LinuxCncCommand {
        timestamp: 0,
        serial: 104,
        command: Some(linuxcnc_grpc::linuxcnc::linux_cnc_command::Command::Home(
            HomeCommand { joint: 3 },
        )),
    };

    let resp = client
        .send_command(command)
        .await
        .expect("SendCommand failed")
        .into_inner();

    assert_eq!(resp.status, RcsStatus::RcsError as i32);
    assert!(resp.not_sent);
    assert_eq!(resp.acknowledged, None);
}

#[tokio::test]
#[serial]
async fn test_send_command_jog() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = LinuxCncServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let command = LinuxCncCommand {
        timestamp: 0,
        serial: 102,
        command: Some(linuxcnc_grpc::linuxcnc::linux_cnc_command::Command::Jog(
            JogCommand {
                r#type: JogType::JogContinuous as i32,
                is_joint: false,
                index: 0,
                velocity: 10.0,
                increment: 0.0,
            },
        )),
    };

    let response = client
        .send_command(command)
        .await
        .expect("SendCommand failed");
    let resp = response.into_inner();

    assert_eq!(resp.serial, 102);
    assert_eq!(resp.status, RcsStatus::RcsDone as i32);
}

#[tokio::test]
#[serial]
async fn test_wait_complete() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = LinuxCncServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let response = client
        .wait_complete(WaitCompleteRequest {
            serial: 50,
            timeout: 5.0,
            ..Default::default()
        })
        .await
        .expect("WaitComplete failed");
    let resp = response.into_inner();

    assert_eq!(resp.serial, 50);
    assert_eq!(resp.status, RcsStatus::RcsDone as i32);
}

#[tokio::test]
#[serial]
async fn test_get_server_info() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = LinuxCncServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let response = client
        .get_server_info(GetServerInfoRequest {})
        .await
        .expect("GetServerInfo failed");
    let server_info = response.into_inner();

    assert_eq!(server_info.server_version, "0.0.0-mock");
    assert!(server_info.linuxcnc_connected);
    assert_eq!(server_info.linuxcnc_version, "2.9.0-mock");
    assert_eq!(server_info.error_channel_mode, "always");
    assert_eq!(server_info.stops_not_taken, 0);
    assert_eq!(server_info.server_instance, "mock-instance");
    assert_eq!(server_info.connection_id, "mock-instance-1");
}

#[tokio::test]
#[serial]
async fn test_stream_status() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = LinuxCncServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let mut stream: Streaming<_> = client
        .stream_status(StreamStatusRequest { interval_ms: 50 })
        .await
        .expect("StreamStatus failed")
        .into_inner();

    let mut count = 0;
    while let Some(result) = stream.next().await {
        let status = result.expect("Stream error");
        assert_eq!(
            status.task.as_ref().expect("task status missing").task_mode,
            TaskMode::ModeManual as i32
        );
        count += 1;
        if count >= 3 {
            break;
        }
    }

    assert_eq!(count, 3);
}

// =============================================================================
// HAL Service Tests
// =============================================================================

#[tokio::test]
#[serial]
async fn test_hal_get_system_status() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = HalServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let response = client
        .get_system_status(GetSystemStatusRequest {})
        .await
        .expect("GetSystemStatus failed");
    let status = response.into_inner();

    // Verify system info
    assert!(status.is_sim);
    assert!(status.is_userspace);
    assert_eq!(status.kernel_version, "mock");

    // Verify pins
    assert_eq!(status.pins.len(), 3);

    // Verify signals
    assert_eq!(status.signals.len(), 2);

    // Verify components
    assert_eq!(status.components.len(), 3);
}

#[tokio::test]
#[serial]
async fn test_hal_query_pins() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = HalServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    // Query all pins
    let response = client
        .query_pins(QueryPinsCommand {
            pattern: "*".to_string(),
        })
        .await
        .expect("QueryPins failed");
    let resp = response.into_inner();

    assert!(resp.success);
    assert_eq!(resp.pins.len(), 3);

    // Query filtered
    let response = client
        .query_pins(QueryPinsCommand {
            pattern: "axis.*".to_string(),
        })
        .await
        .expect("QueryPins failed");
    let resp = response.into_inner();

    assert!(resp.success);
    assert_eq!(resp.pins.len(), 1);
    assert_eq!(resp.pins[0].name, "axis.x.pos-cmd");
}

#[tokio::test]
#[serial]
async fn test_hal_query_signals() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = HalServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let response = client
        .query_signals(QuerySignalsCommand {
            pattern: "*".to_string(),
        })
        .await
        .expect("QuerySignals failed");
    let resp = response.into_inner();

    assert!(resp.success);
    assert_eq!(resp.signals.len(), 2);
}

#[tokio::test]
#[serial]
async fn test_hal_query_params() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = HalServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let response = client
        .query_params(QueryParamsCommand {
            pattern: "*".to_string(),
        })
        .await
        .expect("QueryParams failed");
    let resp = response.into_inner();

    assert!(resp.success);
    assert_eq!(resp.params.len(), 3);
}

#[tokio::test]
#[serial]
async fn test_hal_query_components() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = HalServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let response = client
        .query_components(QueryComponentsCommand {
            pattern: "*".to_string(),
        })
        .await
        .expect("QueryComponents failed");
    let resp = response.into_inner();

    assert!(resp.success);
    assert_eq!(resp.components.len(), 3);

    let names: Vec<&str> = resp.components.iter().map(|c| c.name.as_str()).collect();
    assert!(names.contains(&"axis"));
    assert!(names.contains(&"spindle"));
    assert!(names.contains(&"iocontrol"));
}

#[tokio::test]
#[serial]
async fn test_hal_get_value() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = HalServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let response = client
        .get_value(GetValueCommand {
            name: "axis.x.pos-cmd".to_string(),
        })
        .await
        .expect("GetValue failed");
    let resp = response.into_inner();

    assert!(resp.success);
    assert_eq!(resp.r#type, HalType::HalFloat as i32);
    // Check the float value using the oneof
    if let Some(value) = resp.value {
        if let Some(linuxcnc_grpc::hal::hal_value::Value::FloatValue(v)) = value.value {
            assert_eq!(v, 123.456);
        } else {
            panic!("Expected float value");
        }
    } else {
        panic!("Expected value to be present");
    }
}

#[tokio::test]
#[serial]
async fn test_hal_stream_status() {
    let server = MockServer::start().expect("Failed to start mock server");
    tokio::time::sleep(Duration::from_millis(100)).await;

    let mut client = HalServiceClient::connect(server.address())
        .await
        .expect("Failed to connect");

    let mut stream: Streaming<_> = client
        .stream_status(HalStreamStatusRequest {
            interval_ms: 50,
            filter: vec![],
        })
        .await
        .expect("StreamStatus failed")
        .into_inner();

    let mut count = 0;
    while let Some(result) = stream.next().await {
        let status = result.expect("Stream error");
        assert!(status.is_sim);
        count += 1;
        if count >= 3 {
            break;
        }
    }

    assert_eq!(count, 3);
}
