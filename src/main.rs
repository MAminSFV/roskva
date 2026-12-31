// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
mod correlation;
mod export;
mod input;
mod status;
mod telemetry;

use export::{Encoder, Error, Exporter, Packet};
use input::{Event, Stats};
use roskva_profile::profile;
use std::env;
use std::io;
use std::net::{Ipv4Addr, TcpListener};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::thread;
use std::time::{Duration, Instant};
use telemetry::Telemetry;

const HELP: &str = "roskva-agent serve | replay | status | profile validate | profile preview\n\nprofile: validate YAML or resolve a JSON discovery snapshot on stdin, without telemetry.\nstatus: query the running local agent using its producer token and port.\nserve: authenticated local TCP input on 127.0.0.1 (ROSKVA_PORT, default 43190).\nSet ROSKVA_TOKEN to a secret of 16–256 printable ASCII bytes.\nreplay: read newline-delimited JSON events from stdin and flush at EOF.\nBoth modes export via OTLP/HTTP protobuf (OTEL_EXPORTER_OTLP_ENDPOINT).\nSet ROSKVA_SAMPLE_RATE to a fraction 0..1 (default 1).";
#[derive(Clone, Copy, Default, serde::Serialize)]
struct SignalHealth {
    #[serde(skip)]
    finished_items: u64,
    last_result: Option<&'static str>,
    unconfirmed_items: u64,
    rejected_items: u64,
    queue_dropped_items: u64,
}
#[derive(Default)]
struct ExportStats {
    signals: Mutex<[SignalHealth; 3]>,
    lost: AtomicU64,
    partial: AtomicU64,
    failed: AtomicBool,
}
fn export_loop(rx: mpsc::Receiver<Packet>, exporter: Exporter, stats: Arc<ExportStats>) {
    let mut last_notice = None;
    for packet in rx {
        let outcome = exporter.send(&packet);
        {
            let mut signals = stats.signals.lock().unwrap();
            let signal = &mut signals[packet.signal as usize];
            signal.finished_items = signal.finished_items.saturating_add(packet.items);
            signal.last_result = Some(match outcome {
                Ok(0) => "accepted",
                Ok(n) => {
                    signal.rejected_items = signal.rejected_items.saturating_add(n);
                    "partially_rejected"
                }
                Err(reason) => {
                    signal.unconfirmed_items =
                        signal.unconfirmed_items.saturating_add(packet.items);
                    reason
                }
            });
        }
        let reason = match outcome {
            Ok(0) => continue,
            Ok(n) => {
                stats.partial.fetch_add(n, Ordering::Relaxed);
                "partially_rejected"
            }
            Err(reason) => {
                stats.lost.fetch_add(packet.items, Ordering::Relaxed);
                reason
            }
        };
        stats.failed.store(true, Ordering::Relaxed);
        if last_notice.is_none_or(|t: Instant| t.elapsed() >= Duration::from_secs(5)) {
            eprintln!(
                "OTLP export issue: signal={:?} reason={reason}",
                packet.signal
            );
            last_notice = Some(Instant::now());
        }
    }
}
fn local_credentials() -> Result<(u16, String), Error> {
    let token = env::var("ROSKVA_TOKEN").map_err(|_| "set ROSKVA_TOKEN for local agent access")?;
    if !(16..=256).contains(&token.len()) || !token.bytes().all(|b| b.is_ascii_graphic()) {
        return Err("ROSKVA_TOKEN must contain 16–256 printable non-space ASCII bytes".into());
    }
    let port: u16 = env::var("ROSKVA_PORT")
        .unwrap_or_else(|_| "43190".into())
        .parse()?;
    Ok((port, token))
}
fn run() -> Result<(), Error> {
    let args = env::args().skip(1).collect::<Vec<_>>();
    let replay = match args.as_slice() {
        [cmd, action] if cmd == "profile" => return profile::command(action),
        [cmd] if cmd == "status" => {
            let (port, token) = local_credentials()?;
            return status::query(port, &token);
        }
        [cmd] if cmd == "replay" => true,
        [] => false,
        [cmd] if cmd == "serve" => false,
        [cmd] if cmd == "--version" => {
            println!("{}", env!("CARGO_PKG_VERSION"));
            return Ok(());
        }
        [cmd] if cmd == "--help" || cmd == "-h" => {
            println!("{HELP}");
            return Ok(());
        }
        _ => return Err(HELP.into()),
    };
    let rate: f64 = env::var("ROSKVA_SAMPLE_RATE")
        .unwrap_or_else(|_| "1".into())
        .parse()?;
    if !(0.0..=1.0).contains(&rate) {
        return Err("sample rate must be a finite fraction from 0 to 1".into());
    }
    let exporter = Exporter::from_env()?;
    let origins = exporter.transport_settings();
    let (request, queries) = mpsc::sync_channel::<status::Reply>(4);
    let stop = Arc::new(AtomicBool::new(false));
    let signal_stop = stop.clone();
    ctrlc::set_handler(move || signal_stop.store(true, Ordering::Relaxed))?;
    let input_stats = Arc::new(Stats::default());
    let export_stats = Arc::new(ExportStats::default());
    let (tx, rx) = mpsc::sync_channel::<Event>(512);
    let stats = input_stats.clone();
    let reader = if replay {
        thread::spawn(move || input::read_events(io::stdin().lock(), &tx, &stats, true))
    } else {
        let (port, token) = local_credentials()?;
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, port))?;
        eprintln!(
            "listening on {}; service correlation retention=30s capacity=4096; new collection session",
            listener.local_addr()?
        );
        let stop_reader = stop.clone();
        thread::spawn(move || {
            let result = input::serve(listener, token, tx, stats, stop_reader.clone(), request);
            stop_reader.store(true, Ordering::Relaxed);
            result
        })
    };
    let (done, closed) = mpsc::channel();
    // A retrying route must not occupy another signal's queue or worker.
    let out: [_; 3] = std::array::from_fn(|_| {
        let (sender, packets) = mpsc::sync_channel::<Packet>(8);
        let stats = export_stats.clone();
        let exporter = exporter.clone();
        let done = done.clone();
        thread::spawn(move || {
            export_loop(packets, exporter, stats);
            let _ = done.send(());
        });
        sender
    });
    drop(done);
    drop(exporter);
    let mut submitted = [0_u64; 3];
    let mut state = Telemetry::new(rate);
    if !replay {
        state.activity = Some(status::Activity::default());
    }
    let encoder = Encoder::new()?;
    let resource = encoder.resource_labels();
    let session_start = telemetry::now_ns();
    let session_id = env::var("ROSKVA_SESSION_ID").ok().filter(|id| {
        !replay
            && id.len() == 32
            && id
                .bytes()
                .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
    });
    let mut tick = Instant::now() + Duration::from_secs(1);
    let mut expire_at = Instant::now();
    loop {
        let mut exiting = stop.load(Ordering::Relaxed);
        if exiting {
            // Drain only the backlog already admitted at shutdown. Active producers
            // can keep sending until this process closes their connections.
            for event in rx.try_iter().take(512) {
                state.ingest(event);
            }
        } else {
            match rx.recv_timeout(tick.saturating_duration_since(Instant::now())) {
                Ok(event) => {
                    if Instant::now() >= expire_at {
                        state.expire(Instant::now());
                        expire_at = Instant::now() + Duration::from_secs(1);
                    }
                    state.ingest(event);
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => exiting = true,
                Err(mpsc::RecvTimeoutError::Timeout) => (),
            }
        }
        let timed = Instant::now() >= tick;
        if !(exiting || timed || state.should_flush()) {
            continue;
        }
        for (reason, n) in [
            ("input_full", &input_stats.dropped),
            ("invalid_input", &input_stats.invalid),
            ("producer_disconnected", &input_stats.disconnects),
            ("export_failed", &export_stats.lost),
            ("export_partial", &export_stats.partial),
        ] {
            let n = n.swap(0, Ordering::Relaxed);
            if n > 0 {
                state.health(reason, n);
                eprintln!("collection health: {reason}={n}");
            }
        }
        if timed || exiting {
            state.expire(Instant::now());
        }
        for packet in encoder.batch(state.drain(timed || exiting)) {
            let signal = packet.signal as usize;
            let items = packet.items;
            if replay {
                out[signal]
                    .send(packet)
                    .map_err(|_| "export worker stopped")?;
            } else if let Err(err) = out[signal].try_send(packet) {
                let lost = match err {
                    mpsc::TrySendError::Full(p) => {
                        let mut signals = export_stats.signals.lock().unwrap();
                        let signal = &mut signals[p.signal as usize];
                        signal.queue_dropped_items =
                            signal.queue_dropped_items.saturating_add(p.items);
                        p.items
                    }
                    mpsc::TrySendError::Disconnected(_) => {
                        return Err("export worker stopped".into());
                    }
                };
                export_stats.lost.fetch_add(lost, Ordering::Relaxed);
                continue;
            }
            submitted[signal] = submitted[signal].saturating_add(items);
        }
        if timed && let Ok(first) = queries.try_recv() {
            let mut snapshot = state.activity.as_ref().unwrap().snapshot();
            snapshot["schema"] = 1.into();
            snapshot["profile_protocol"] = profile::PROFILE_PROTOCOL.into();
            snapshot["observation"] = state.observation_status();
            snapshot["session_start_unix_ns"] = session_start.into();
            if let Some(id) = &session_id {
                snapshot["session_id"] = id.as_str().into();
            }
            snapshot["as_of_unix_ns"] = telemetry::now_ns().into();
            snapshot["sample_rate"] = rate.into();
            snapshot["resource"] = resource.clone();
            snapshot["collection_events"] = state.local_health();
            snapshot["export_origins"] = origins.clone();
            snapshot["authenticated_producers"] = input_stats
                .authenticated_producers
                .load(Ordering::Relaxed)
                .into();
            let [logs, metrics, traces] = *export_stats.signals.lock().unwrap();
            snapshot["export"] =
                serde_json::json!({"logs":logs, "metrics":metrics, "traces":traces});
            let bytes = serde_json::to_vec(&snapshot)?;
            for reply in std::iter::once(first).chain(queries.try_iter()).take(4) {
                let _ = reply.try_send(bytes.clone());
            }
        }
        if exiting {
            break;
        }
        if timed {
            tick = Instant::now() + Duration::from_secs(1);
        }
    }
    let workers = out.len();
    drop(out);
    if !replay || !stop.load(Ordering::Relaxed) {
        reader.join().map_err(|_| "input worker failed")??;
    }
    // One shared shutdown budget, regardless of how many routes are stalled.
    let deadline = Instant::now() + Duration::from_secs(if replay { 60 } else { 5 });
    if (0..workers).any(|_| {
        closed
            .recv_timeout(deadline.saturating_duration_since(Instant::now()))
            .is_err()
    }) {
        let signals = export_stats.signals.lock().unwrap();
        let [logs, metrics, traces] =
            std::array::from_fn(|i| submitted[i].saturating_sub(signals[i].finished_items));
        return Err(format!(
            "export flush deadline expired; pending items: logs={logs} metrics={metrics} traces={traces}"
        ).into());
    }
    if replay && export_stats.failed.load(Ordering::Relaxed) {
        return Err("OTLP replay was partially or fully rejected".into());
    }
    Ok(())
}
fn main() {
    if let Err(err) = run() {
        eprintln!("roskva-agent: {err}");
        std::process::exit(1);
    }
}
