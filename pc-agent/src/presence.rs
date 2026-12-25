use std::collections::HashSet;
use std::thread;
use std::time::Duration;

use crate::brain_client::BrainClient;
use crate::config::Config;
use crate::ui::{UiCommand, UiSender};
use crate::win_system::{idle_seconds, is_fullscreen_exclusive};

pub fn spawn_presence_loop(config: Config, brain: BrainClient, ui: UiSender) {
    thread::Builder::new()
        .name("kova-presence".into())
        .spawn(move || {
            let mut seen_ids: HashSet<i64> = HashSet::new();
            let interval = Duration::from_secs(config.presence_interval_secs.max(5));

            loop {
                let idle = idle_seconds();
                let fullscreen = is_fullscreen_exclusive();
                let active = idle < config.idle_active_threshold_secs;

                // Silently ignore transient connectivity issues (e.g. phone asleep / Brain restarting).
                let _ = brain.report_presence(active, fullscreen, idle);

                // Only show desktop corner toasts when user is active at the PC and NOT in fullscreen-exclusive mode.
                if active && !fullscreen {
                    if let Ok(items) = brain.poll_pending_notifications() {
                        for item in items {
                            if item.delivered || seen_ids.contains(&item.id) {
                                continue;
                            }
                            seen_ids.insert(item.id);
                            ui.send(UiCommand::ShowToast {
                                title: item.title,
                                body: item.body,
                            });
                            let _ = brain.ack_notification(item.id);
                        }
                        if seen_ids.len() > 256 {
                            seen_ids.clear();
                        }
                    }
                }

                thread::sleep(interval);
            }
        })
        .expect("failed to spawn presence thread");
}
