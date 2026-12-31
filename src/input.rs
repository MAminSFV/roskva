// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
mod profile_poll;
pub use profile_poll::ProfilePoll;
use serde::Deserialize;
use std::io::{self, BufRead, BufReader, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::mpsc::{SyncSender, TrySendError};
use std::thread;
use std::time::Duration;

#[derive(Debug, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Event {
    ProfilePoll(ProfilePoll),
    Graph {
        nodes: u32,
        publishers: u32,
        subscriptions: u32,
    },
    Topic {
        topic: String,
        count: u32,
        gap_ns: Option<u64>,
        receipt_unix_ns: Option<u64>,
        visible: Option<u32>,
        matched: Option<u32>,
        coverage: String,
    },
    Log {
        body: String,
        logger: String,
        severity: u32,
        stamp_ns: i64,
        observed_unix_ns: Option<u64>,
        clock: String,
        #[serde(default)]
        file: String,
        #[serde(default)]
        function: String,
        #[serde(default)]
        line: u32,
    },
    Service {
        service: String,
        gid: String,
        sequence: i64,
        phase: Phase,
        stamp_ns: i64,
        clock: String,
        epoch: u64,
    },
    Callback {
        boundary: Boundary,
        kind: Kind,
        runtime: String,
        entity: String,
        process: String,
        invocation: String,
        duration_ns: u64,
        timer: Option<TimerTiming>,
        start_unix_ns: Option<u64>,
        outcome: String,
        delivery: Option<String>,
        entity_instance: Option<String>,
    },
    Health {
        reason: String,
        count: u64,
    },
}

/// Relative to this invocation's scheduled release on the timer's steady clock.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TimerTiming {
    pub start_delay_ns: u64,
    pub deadline_ns: Option<u64>,
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum Phase {
    Request,
    Response,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    Subscription,
    Timer,
    Service,
}
impl Kind {
    pub fn label(&self) -> &'static str {
        match self {
            Self::Subscription => "subscription",
            Self::Timer => "timer",
            Self::Service => "service",
        }
    }
}
#[derive(Debug, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Boundary {
    Invoke,
    Dispatch,
}
impl Boundary {
    pub fn name(&self) -> &'static str {
        match self {
            Self::Invoke => "ros2.callback.invoke",
            Self::Dispatch => "ros2.executor.dispatch",
        }
    }
}

impl Event {
    // Live and replay check the same cross-field invariants before admission.
    fn valid(&self) -> bool {
        match self {
            Self::ProfilePoll(poll) => poll.valid(),
            Self::Topic {
                count,
                receipt_unix_ns: Some(stamp),
                ..
            } => *count > 0 && valid_stamp(*stamp),
            _ => true,
        }
    }
}

fn valid_stamp(ns: u64) -> bool {
    (1..=i64::MAX as u64).contains(&ns)
}

const MAX_FRAME: usize = 32 * 1024;
pub fn line<R: BufRead>(reader: &mut R, buffer: &mut Vec<u8>, max: usize) -> io::Result<bool> {
    buffer.clear();
    loop {
        let part = reader.fill_buf()?;
        if part.is_empty() {
            return if buffer.is_empty() {
                Ok(false)
            } else {
                Err(io::ErrorKind::UnexpectedEof.into())
            };
        }
        let end = part.iter().position(|b| *b == b'\n');
        let len = end.unwrap_or(part.len());
        if len > max - buffer.len() {
            return Err(io::ErrorKind::InvalidData.into());
        }
        buffer.extend_from_slice(&part[..len]);
        reader.consume(len + usize::from(end.is_some()));
        if end.is_some() {
            return Ok(true);
        }
    }
}

#[derive(Default)]
pub struct Stats {
    pub invalid: AtomicU64,
    pub dropped: AtomicU64,
    pub disconnects: AtomicU64,
    pub authenticated_producers: AtomicUsize,
}
pub fn read_events<R: BufRead>(
    mut reader: R,
    tx: &SyncSender<Event>,
    stats: &Stats,
    replay: bool,
) -> io::Result<()> {
    let mut buffer = Vec::new();
    while line(&mut reader, &mut buffer, MAX_FRAME)? {
        let event = match serde_json::from_slice::<Event>(&buffer) {
            Ok(value) if value.valid() => value,
            _ => {
                stats.invalid.fetch_add(1, Ordering::Relaxed);
                if replay {
                    return Err(io::ErrorKind::InvalidData.into());
                }
                continue;
            }
        };
        if replay {
            if tx.send(event).is_err() {
                break;
            }
        } else {
            match tx.try_send(event) {
                Ok(()) => (),
                Err(TrySendError::Full(_)) => {
                    stats.dropped.fetch_add(1, Ordering::Relaxed);
                }
                Err(TrySendError::Disconnected(_)) => break,
            }
        }
    }
    Ok(())
}

fn connection(
    stream: TcpStream,
    token: &[u8],
    tx: SyncSender<Event>,
    stats: &Stats,
    queries: SyncSender<crate::status::Reply>,
) -> io::Result<()> {
    // Accepted sockets can inherit the listener's nonblocking flag on BSD.
    // Each producer has a dedicated blocking reader after admission.
    stream.set_nonblocking(false)?;
    stream.set_read_timeout(Some(Duration::from_secs(3)))?;
    stream.set_write_timeout(Some(Duration::from_secs(1)))?;
    let mut reader = BufReader::new(stream);
    let mut supplied = Vec::new();
    if !line(
        &mut reader,
        &mut supplied,
        256 + crate::status::PREFIX.len(),
    )? {
        return Ok(());
    }
    if supplied.strip_prefix(crate::status::PREFIX) == Some(token) {
        let (reply, result) = std::sync::mpsc::sync_channel(1);
        if queries.try_send(reply).is_ok()
            && let Ok(bytes) = result.recv_timeout(Duration::from_secs(2))
        {
            reader.get_mut().write_all(&bytes)?;
            reader.get_mut().write_all(b"\n")?;
        }
        return Ok(());
    }
    if supplied != token {
        return Ok(());
    }
    if stats
        .authenticated_producers
        .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |n| {
            (n < 32).then_some(n + 1)
        })
        .is_err()
    {
        return Ok(());
    }
    let result = (|| {
        reader.get_mut().write_all(b"OK\n")?;
        reader.get_ref().set_read_timeout(None)?;
        read_events(reader, &tx, stats, false)
    })();
    stats
        .authenticated_producers
        .fetch_sub(1, Ordering::Relaxed);
    stats.disconnects.fetch_add(1, Ordering::Relaxed);
    result
}

pub fn serve(
    listener: TcpListener,
    token: String,
    tx: SyncSender<Event>,
    stats: Arc<Stats>,
    stop: Arc<AtomicBool>,
    queries: SyncSender<crate::status::Reply>,
) -> io::Result<()> {
    listener.set_nonblocking(true)?;
    let active = Arc::new(AtomicUsize::new(0));
    let token = Arc::new(token);
    while !stop.load(Ordering::Relaxed) {
        let stream = match listener.accept() {
            Ok((stream, _)) => stream,
            Err(err) if err.kind() == io::ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(20));
                continue;
            }
            Err(err) => return Err(err),
        };
        // Allow a bounded set of status/authentication requests beside 32 producers.
        if active.load(Ordering::Relaxed) >= 36 {
            continue;
        }
        active.fetch_add(1, Ordering::Relaxed);
        let (active, token, tx, stats) = (active.clone(), token.clone(), tx.clone(), stats.clone());
        let queries = queries.clone();
        thread::spawn(move || {
            if connection(stream, token.as_bytes(), tx, &stats, queries).is_err() {
                stats.invalid.fetch_add(1, Ordering::Relaxed);
            }
            active.fetch_sub(1, Ordering::Relaxed);
        });
    }
    Ok(())
}
