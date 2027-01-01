// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Observer ABI v2. Calls on one handle are serialized by its owner. No borrowed
//! input survives a call. The only returned string is owned by the handle.
use super::{MAX_PREVIEW_BYTES, MAX_PROFILE_BYTES, Profile, live::Live, parse};
use std::{
    ffi::{CString, c_char},
    panic::{AssertUnwindSafe, catch_unwind},
    ptr, slice, str,
};

struct Session {
    profile: Profile,
    live: Live,
    reply: CString,
}

#[unsafe(no_mangle)]
extern "C" fn roskva_profile_abi() -> u32 {
    2
}

// SAFETY: callers supply a readable region of length len for this call.
// Sized byte slices avoid truncation at embedded NULs.
unsafe fn input<'a>(data: *const u8, len: usize, limit: usize) -> Option<&'a str> {
    if data.is_null() || len > limit {
        return None;
    }
    str::from_utf8(unsafe { slice::from_raw_parts(data, len) }).ok()
}

/// # Safety
/// Input is readable for len bytes. Release successful handles once with drop.
#[unsafe(no_mangle)]
unsafe extern "C" fn roskva_profile_new(
    data: *const u8,
    len: usize,
    interval_ns: u64,
) -> *mut Session {
    catch_unwind(|| {
        let yaml = unsafe { input(data, len, MAX_PROFILE_BYTES) }?;
        let profile = parse(yaml).ok()?;
        if !super::POLL_INTERVAL_NS.contains(&interval_ns) {
            return None;
        }
        let mut live = Live::new(&profile).ok()?;
        live.set_interval(std::time::Duration::from_nanos(interval_ns));
        Some(Box::into_raw(Box::new(Session {
            profile,
            live,
            reply: CString::default(),
        })))
    })
    .ok()
    .flatten()
    .unwrap_or(ptr::null_mut())
}

/// # Safety
/// Session is null or an owned, live handle with no concurrent users.
#[unsafe(no_mangle)]
unsafe extern "C" fn roskva_profile_drop(session: *mut Session) {
    if !session.is_null() {
        drop(unsafe { Box::from_raw(session) });
    }
}

/// # Safety
/// Session is live for this call.
#[unsafe(no_mangle)]
unsafe extern "C" fn roskva_profile_logs(session: *const Session) -> u32 {
    unsafe { session.as_ref() }
        .filter(|s| s.profile.logs.enabled)
        .and_then(|s| s.profile.logs.min_severity)
        .map_or(0, |level| level as u32)
}

/// # Safety
/// Session is live and name is readable for len bytes. Only 1 means admit.
/// 0 means filtered, 2 means unclassifiable and -1 indicates an engine failure.
#[unsafe(no_mangle)]
unsafe extern "C" fn roskva_profile_log(
    session: *const Session,
    name: *const u8,
    len: usize,
    severity: u32,
) -> i32 {
    catch_unwind(|| {
        let Some(session) = (unsafe { session.as_ref() }) else {
            return -1;
        };
        match unsafe { input(name, len, 1024) }
            .and_then(|s| session.profile.logs.allows(s, severity))
        {
            Some(true) => 1,
            Some(false) => 0,
            None => 2,
        }
    })
    .unwrap_or(-1)
}

/// # Safety
/// Exclusive live session and readable JSON snapshot. The returned string
/// remains valid only until the next update or destruction of this session.
#[unsafe(no_mangle)]
unsafe extern "C" fn roskva_profile_update(
    session: *mut Session,
    data: *const u8,
    len: usize,
) -> *const c_char {
    catch_unwind(AssertUnwindSafe(|| {
        let s = unsafe { session.as_mut() }?;
        let snapshot = unsafe { input(data, len, MAX_PREVIEW_BYTES) }?;
        let graph: Option<super::Graph> = serde_json::from_str(snapshot).ok()?;
        // An unavailable poll invalidates node absence evidence. Topic
        // admission stays untouched. No topics key means preserve readers.
        let bytes = match graph.and_then(|graph| s.live.reconcile(&s.profile, graph).ok()) {
            Some(update) => serde_json::to_vec(&update).ok()?,
            None => {
                serde_json::to_vec(&serde_json::json!({"presence":s.live.unavailable()})).ok()?
            }
        };
        s.reply = CString::new(bytes).ok()?;
        Some(s.reply.as_ptr())
    }))
    .ok()
    .flatten()
    .unwrap_or(ptr::null())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::CStr;

    #[test]
    fn invalid_inputs_and_engine_failure_are_distinct_from_policy_rejection() {
        let yaml =
            b"version: 1\nlogs: {enabled: true, min_severity: WARN, loggers: {include: ['**']}}";
        let oversized = vec![b' '; MAX_PROFILE_BYTES + 1];
        let invalid = [0xff];
        let logger = b"nav\0hidden";
        let invalid_name = br#"{"nodes":[],"topics":{"relative":[]}}"#;
        // All pointers here refer to the arrays above for the duration of the
        // call. Copy the response before releasing the single session.
        unsafe {
            assert!(roskva_profile_new(oversized.as_ptr(), oversized.len(), 100_000_000).is_null());
            assert!(roskva_profile_new(invalid.as_ptr(), invalid.len(), 100_000_000).is_null());
            assert!(roskva_profile_new(yaml.as_ptr(), yaml.len(), 0).is_null());
            let session = roskva_profile_new(yaml.as_ptr(), yaml.len(), 100_000_000);
            assert!(!session.is_null());
            assert_eq!(roskva_profile_logs(session), 30);
            assert_eq!(roskva_profile_log(session, logger.as_ptr(), 3, 30), 1);
            assert_eq!(roskva_profile_log(session, logger.as_ptr(), 3, 20), 0);
            for name in [logger.as_slice(), &invalid] {
                assert_eq!(
                    roskva_profile_log(session, name.as_ptr(), name.len(), 40),
                    2
                );
            }
            assert!(roskva_profile_update(session, invalid.as_ptr(), invalid.len()).is_null());
            let reply = roskva_profile_update(session, invalid_name.as_ptr(), invalid_name.len());
            assert!(!reply.is_null());
            let unavailable: serde_json::Value =
                serde_json::from_slice(CStr::from_ptr(reply).to_bytes()).unwrap();
            assert!(unavailable.get("topics").is_none());
            assert!(unavailable["presence"]["nodes"].is_array());
            roskva_profile_drop(session);
            roskva_profile_drop(ptr::null_mut());
            assert_eq!(roskva_profile_log(ptr::null(), logger.as_ptr(), 3, 50), -1);
        }
    }
}
