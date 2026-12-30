# coding=utf-8
"""
OctoPrint-NASBackup  -  __init__.py
"""
from __future__ import absolute_import, unicode_literals

import datetime
import glob
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import traceback
import zipfile
from collections import deque

import flask
import octoprint.plugin
from octoprint.access.permissions import Permissions

MAX_LOG_ENTRIES = 400

# Translated in nasbackup.js - keep both in sync.
INVALID_SUBDIR_MESSAGE = (
    "The sub-directory must not contain quotes, semicolons or control characters."
)

# Raspberry Pi boot partition (the FAT partition visible when the SD card is
# put into a Windows PC). Older images / OctoPi mount it at /boot, Bookworm
# and newer at /boot/firmware. Paths that don't exist are skipped.
BOOT_PARTITION_ITEMS = (
    "/boot/config.txt",
    "/boot/cmdline.txt",
    "/boot/octopi.txt",
    "/boot/octopi-network.txt",
    "/boot/octopi-wpa-supplicant.txt",
    "/boot/firmware/config.txt",
    "/boot/firmware/cmdline.txt",
)


class NasBackupPlugin(
    octoprint.plugin.SettingsPlugin,
    octoprint.plugin.TemplatePlugin,
    octoprint.plugin.AssetPlugin,
    octoprint.plugin.StartupPlugin,
    octoprint.plugin.ShutdownPlugin,
    octoprint.plugin.SimpleApiPlugin,
    octoprint.plugin.EventHandlerPlugin,
):

    def __init__(self):
        self._schedule_thread     = None
        self._schedule_stop       = threading.Event()
        # Incremented every time _reschedule() runs; a running _schedule_loop()
        # compares its captured value against this to know it has been
        # superseded, even if the old thread is still blocked inside a
        # long-running backup and doesn't notice _schedule_stop being set.
        self._schedule_generation = 0
        self._startup_timer    = None
        self._next_run         = None   # datetime or None
        self._backup_running   = False
        self._backup_lock      = threading.Lock()
        self._log_entries      = deque(maxlen=MAX_LOG_ENTRIES)
        self._current_run_entries = None
        # Set by on_event() once OctoPrint's own backup plugin reports the
        # ZIP is finished, so _trigger_octoprint_backup() doesn't have to
        # rely purely on polling with a fixed timeout.
        self._backup_created_event = threading.Event()
        self._backup_created_path  = None
        self._last_status      = {
            "status":  "never",
            "message": "No backup has been run yet.",
            "time":    None,
        }

    # -- SettingsPlugin --------------------------------------------------------

    def get_settings_defaults(self):
        return dict(
            enabled=True,
            # Schedule
            schedule_type="daily",
            schedule_time="03:00",
            schedule_day_of_week=0,
            schedule_day_of_month=1,
            only_when_idle=True,
            # Startup backup
            backup_on_startup=False,
            startup_delay=10,
            backup_on_startup_cold_boot=True,
            backup_on_startup_system_restart=True,
            backup_on_startup_octoprint_restart=True,
            # Transfer
            transfer_mode="smbclient",
            local_path="/mnt/octoprint_backup",
            # SMB
            smb_host="192.168.1.11",
            smb_share="backup",
            smb_subdir="OctoPrint",
            smb_username="",
            smb_password="",
            smb_domain="",
            smb_version="3.0",
            smb_encrypt=False,
            # Backup options
            exclude_uploads=False,
            exclude_timelapse=True,
            local_keep_count=5,
            # System files
            system_backup_enabled=False,
            system_backup_items=(
                "/etc/fstab\n"
                "/etc/hostname\n"
                "/etc/hosts\n"
                "/home/pi/.octoprint/config.yaml\n"
                "/etc/crontab\n"
                + "\n".join(BOOT_PARTITION_ITEMS)
            ),
            # Retention
            retention_enabled=True,
            keep_daily=7,
            keep_weekly=8,
            keep_monthly=12,
            keep_yearly=5,
            # Misc
            # NOTE: stored as string "true"/"false" because KO radio buttons
            # send strings. Use _get_bool() helper, not get_boolean().
            server_name_auto="true",
            server_name_manual="OctoPrint",
            copy_log_to_nas=False,
            # Upload verification
            verify_upload_size=True,
            verify_upload_zip=True,
        )

    def get_settings_restricted_paths(self):
        # Without this, everyone with "Settings Access" (by default also
        # read-only users) gets the NAS login via GET /api/settings.
        return {"admin": [["smb_username"], ["smb_password"], ["smb_domain"]]}

    def get_settings_version(self):
        return 1

    def on_settings_migrate(self, target, current):
        if current is None or current < 1:
            # Installs that already customized the path list keep their own
            # list, so new defaults wouldn't reach them - append the boot
            # partition files once. Untouched lists pick up the new default.
            items = self._get_system_items()
            missing = [x for x in BOOT_PARTITION_ITEMS if x not in items]
            if items and missing:
                self._settings.set(
                    ["system_backup_items"], "\n".join(items + missing)
                )

    def on_settings_save(self, data):
        old_enabled  = self._get_bool("enabled")
        old_stype    = self._settings.get(["schedule_type"])
        old_stime    = self._settings.get(["schedule_time"])

        octoprint.plugin.SettingsPlugin.on_settings_save(self, data)
        self._force_smb_mode()

        new_enabled  = self._get_bool("enabled")
        new_stype    = self._settings.get(["schedule_type"])
        new_stime    = self._settings.get(["schedule_time"])

        self._plugin_log(
            "Settings saved. enabled={} schedule_type={} schedule_time={} "
            "transfer_mode={} smb_host={} smb_share={} smb_subdir={}".format(
                new_enabled,
                new_stype,
                new_stime,
                self._settings.get(["transfer_mode"]),
                self._settings.get(["smb_host"]),
                self._settings.get(["smb_share"]),
                self._settings.get(["smb_subdir"]),
            )
        )

        if old_enabled != new_enabled or old_stype != new_stype or old_stime != new_stime:
            self._plugin_log("Schedule-relevant setting changed, rescheduling.")
            self._reschedule()

    # -- TemplatePlugin --------------------------------------------------------

    def is_template_autoescaped(self):
        return True

    def get_template_configs(self):
        return [dict(
            type="settings",
            name="NAS Backup",
            template="nasbackup_settings.jinja2",
            custom_bindings=True,
        )]

    # -- AssetPlugin -----------------------------------------------------------

    def get_assets(self):
        return dict(js=["js/nasbackup.js"], css=["css/nasbackup.css"])

    # -- SoftwareUpdate (hook only) --------------------------------------------

    def get_update_information(self):
        return dict(
            nasbackup=dict(
                displayName=__plugin_name__,
                displayVersion=self._plugin_version,
                type="github_release",
                user="KrX3D",
                repo="OctoPrint-NASBackup",
                current=self._plugin_version,
                pip="https://github.com/KrX3D/OctoPrint-NASBackup/archive/{target_version}.zip",
            )
        )

    # -- StartupPlugin ---------------------------------------------------------

    def on_after_startup(self):
        self._force_smb_mode()
        self._plugin_log(
            "NAS Backup plugin started (v{})".format(self._plugin_version)
        )

        enabled         = self._get_bool("enabled")
        backup_on_start = self._get_bool("backup_on_startup")
        delay           = int(self._settings.get(["startup_delay"]) or 10)
        startup_kind    = self._detect_startup_kind()
        startup_event_enabled = self._get_bool(
            "backup_on_startup_{}".format(startup_kind)
        ) if startup_kind in ("cold_boot", "system_restart", "octoprint_restart") else False

        self._plugin_log(
            "Startup config: enabled={} backup_on_startup={} startup_delay={}s startup_kind={} "
            "kind_enabled={} server_name_auto={} transfer_mode={}".format(
                enabled,
                backup_on_start,
                delay,
                startup_kind,
                startup_event_enabled,
                self._settings.get(["server_name_auto"]),
                self._settings.get(["transfer_mode"]),
            )
        )

        # Start the schedule thread
        self._reschedule()

        # Startup backup
        if enabled and backup_on_start and startup_event_enabled:
            self._plugin_log("Startup backup armed - will fire in {}s.".format(delay))
            self._startup_timer = threading.Timer(
                delay, lambda: self._run_backup(source="startup_{}".format(startup_kind))
            )
            self._startup_timer.daemon = True
            self._startup_timer.start()
        else:
            self._plugin_log(
                "Startup backup NOT armed (enabled={}, backup_on_startup={}, kind_enabled={}).".format(
                    enabled, backup_on_start, startup_event_enabled
                )
            )

        self._write_startup_state({
            "boot_id": self._get_boot_id(),
            "last_startup_ts": time.time(),
            # consume marker after startup classification
            "last_shutdown_ts": 0,
            "last_shutdown_boot_id": None,
        })

    # -- ShutdownPlugin --------------------------------------------------------

    def on_shutdown(self):
        self._schedule_generation += 1
        self._schedule_stop.set()
        if self._startup_timer is not None:
            self._startup_timer.cancel()
            self._startup_timer = None
        self._write_startup_state({
            "boot_id": self._get_boot_id(),
            "last_shutdown_ts": time.time(),
            "last_shutdown_boot_id": self._get_boot_id(),
        })

    # -- EventHandlerPlugin ------------------------------------------------

    def on_event(self, event, payload):
        # Fired by OctoPrint's own bundled backup plugin once its background
        # thread has finished writing the ZIP. Used by
        # _trigger_octoprint_backup() to detect completion without waiting
        # out a fixed polling timeout.
        if event == "plugin_backup_backup_created":
            path = (payload or {}).get("path")
            if path:
                self._backup_created_path = path
                self._backup_created_event.set()

    # -- SimpleApiPlugin -------------------------------------------------------

    def get_api_commands(self):
        return dict(
            trigger_backup=[],
            test_connection=[],
            clear_logs=[],
        )

    def is_api_protected(self):
        return True

    @staticmethod
    def _require_settings_permission():
        # is_api_protected() only checks for a login (OctoPrint 1.11.2+).
        if not Permissions.SETTINGS.can():
            flask.abort(403)

    def on_api_command(self, command, data):
        self._require_settings_permission()
        self._plugin_log("API command received: {}".format(command))

        if command == "trigger_backup":
            if self._backup_running:
                self._plugin_log("Trigger rejected - backup already running.")
                return flask.jsonify({
                    "success": False,
                    "message": "A backup is already running."
                }), 409
            t = threading.Thread(
                target=lambda: self._run_backup(source="manual"),
                name="nasbackup-thread",
                daemon=True
            )
            t.start()
            return flask.jsonify({"success": True, "message": "Backup started."})

        elif command == "test_connection":
            result = self._test_connection()
            self._plugin_log("Test connection result: {}".format(result))
            return flask.jsonify(result)

        elif command == "clear_logs":
            self._log_entries.clear()
            return flask.jsonify({"success": True})
        return flask.abort(400)

    def on_api_get(self, request):
        self._require_settings_permission()
        next_run_str = None
        if self._next_run is not None:
            try:
                next_run_str = self._next_run.strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                pass

        return flask.jsonify(dict(
            running=self._backup_running,
            last_status=self._last_status,
            next_run=next_run_str,
            plugin_version=self._plugin_version,
            startup_pending=(
                self._startup_timer is not None and self._startup_timer.is_alive()
            ),
            smbclient_installed=bool(shutil.which("smbclient")),
            smbclient_install_hint=self._suggest_install_command(),
            logs=list(self._log_entries),
        ))

    # -- Scheduling (pure Python, no APScheduler needed) -----------------------

    def _reschedule(self):
        """Stop existing schedule thread and start a new one with current settings."""
        # Bump the generation so any previous _schedule_loop() (even one
        # currently blocked inside a long-running _run_backup() call) will
        # recognize it has been superseded and exit instead of continuing to
        # run alongside the new thread. Relying solely on join(timeout=2)
        # here was not enough - a scheduled backup can easily run longer
        # than 2s, and _schedule_stop.clear() right after would silently
        # "unpause" that still-running old thread, leaving two schedule
        # loops alive and both firing backups independently.
        self._schedule_generation += 1
        generation = self._schedule_generation

        # Wake a currently-sleeping old thread so it notices sooner; harmless
        # if no thread is waiting on it right now.
        self._schedule_stop.set()
        self._schedule_stop.clear()

        self._next_run = None

        if not self._get_bool("enabled"):
            self._plugin_log("Scheduling skipped - plugin disabled.")
            return

        schedule_type = self._settings.get(["schedule_type"])
        if schedule_type == "disabled":
            self._plugin_log("Schedule type is disabled - manual trigger only.")
            return

        next_run = self._calc_next_run()
        if next_run is None:
            self._plugin_log(
                "WARNING: Could not calculate next run for type '{}'.".format(schedule_type)
            )
            return

        self._next_run = next_run
        self._plugin_log(
            "Backup scheduled: type={} next_run={}".format(
                schedule_type, next_run.strftime("%Y-%m-%d %H:%M:%S")
            )
        )

        self._schedule_thread = threading.Thread(
            target=self._schedule_loop, args=(generation,), name="nasbackup-scheduler", daemon=True
        )
        self._schedule_thread.start()

    def _schedule_loop(self, generation):
        """
        Runs in background thread. Sleeps until next_run, fires backup,
        recalculates next_run, repeats. Exits as soon as `generation` no
        longer matches self._schedule_generation, i.e. _reschedule() has
        started a newer loop.
        """
        def superseded():
            return self._schedule_generation != generation

        while not superseded():
            now     = datetime.datetime.now()
            target  = self._next_run

            if target is None:
                break

            wait_seconds = (target - now).total_seconds()

            if wait_seconds > 0:
                # Sleep in 30s chunks so we can respond to being superseded
                while wait_seconds > 0 and not superseded():
                    chunk = min(30, wait_seconds)
                    self._schedule_stop.wait(chunk)
                    wait_seconds -= chunk

            if superseded():
                break

            # Fire backup
            self._plugin_log("Scheduled backup firing now.")
            self._plugin_manager.send_plugin_message(
                self._identifier, {"event": "scheduled_backup_started"}
            )
            self._run_backup(source="scheduled")

            if superseded():
                break

            # Calculate next run
            next_run = self._calc_next_run()
            if next_run is None:
                break
            self._next_run = next_run
            self._plugin_log(
                "Next scheduled backup: {}".format(
                    next_run.strftime("%Y-%m-%d %H:%M:%S")
                )
            )

    def _calc_next_run(self):
        """Calculate the next datetime this backup should run."""
        schedule_type = self._settings.get(["schedule_type"])
        time_str      = self._settings.get(["schedule_time"]) or "03:00"

        try:
            hour, minute = map(int, time_str.split(":"))
        except Exception:
            self._plugin_log(
                "Invalid schedule_time '{}', defaulting to 03:00".format(time_str)
            )
            hour, minute = 3, 0

        now = datetime.datetime.now()

        if schedule_type == "daily":
            candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= now:
                candidate += datetime.timedelta(days=1)
            return candidate

        elif schedule_type == "weekly":
            dow = int(self._settings.get(["schedule_day_of_week"]) or 0)
            # dow: 0=Mon ... 6=Sun, matches Python weekday()
            candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            days_ahead = (dow - now.weekday()) % 7
            if days_ahead == 0 and candidate <= now:
                days_ahead = 7
            return candidate + datetime.timedelta(days=days_ahead)

        elif schedule_type == "monthly":
            dom = max(1, min(28, int(self._settings.get(["schedule_day_of_month"]) or 1)))
            # Try this month first
            try:
                candidate = now.replace(
                    day=dom, hour=hour, minute=minute, second=0, microsecond=0
                )
            except ValueError:
                candidate = None

            if candidate is None or candidate <= now:
                # Move to next month
                if now.month == 12:
                    next_month = now.replace(year=now.year + 1, month=1)
                else:
                    next_month = now.replace(month=now.month + 1)
                try:
                    candidate = next_month.replace(
                        day=dom, hour=hour, minute=minute, second=0, microsecond=0
                    )
                except ValueError:
                    return None
            return candidate

        return None

    # -- Path variable resolution ----------------------------------------------

    def _resolve_vars(self, path):
        try:
            hostname = socket.gethostname()
        except Exception:
            hostname = "octopi"
        return (path or "").replace("{hostname}", hostname)

    # -- Boolean helper --------------------------------------------------------

    def _get_bool(self, key):
        """
        Safe boolean getter that handles both Python bool and string "true"/"false"
        (KO radio buttons send strings back; checkboxes send actual booleans).
        """
        val = self._settings.get([key])
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("true", "1", "yes")
        return bool(val)

    # -- Core backup orchestration ---------------------------------------------

    def _run_backup(self, source="manual"):
        acquired = self._backup_lock.acquire(blocking=False)
        if not acquired:
            self._plugin_log("Could not acquire backup lock - already running.")
            return
        if self._backup_running:
            self._backup_lock.release()
            return
        self._backup_running = True
        self._backup_lock.release()

        start_time = datetime.datetime.now()
        timestamp  = start_time.strftime("%Y-%m-%d_%H%M%S")
        self._current_run_entries = []

        try:
            self._log("=" * 60)
            self._log("NAS Backup started  [{} v{}]".format(
                socket.gethostname(), self._plugin_version))
            self._log("Trigger       : {}".format(source))
            self._log("Timestamp     : {}".format(timestamp))
            self._log("Plugin enabled: {}".format(self._get_bool("enabled")))
            self._log("Transfer mode : {}".format(self._settings.get(["transfer_mode"])))
            self._log("=" * 60)

            if not self._get_bool("enabled"):
                self._log("Plugin is disabled - aborting.", "WARNING")
                self._set_status("skipped", "Skipped - plugin disabled.")
                return

            if not shutil.which("smbclient"):
                hint = self._suggest_install_command()
                self._log("smbclient missing - cannot run backup.", "ERROR")
                self._set_status("failed", "smbclient missing. {}".format(hint))
                return

            if self._get_bool("only_when_idle"):
                printing = self._printer.is_printing()
                paused   = self._printer.is_paused()
                self._log("Idle check: printing={} paused={}".format(printing, paused))
                if printing or paused:
                    self._log("Printer is busy - skipping.")
                    self._set_status("skipped", "Skipped - printer busy.")
                    return

            server_name   = self._get_server_name()
            transfer_mode = self._get_transfer_mode()
            self._get_smb_subdir()  # reject a bad path before creating a ZIP
            self._log("Server name   : {}".format(server_name))
            self._log("Transfer mode : {}".format(transfer_mode))

            # Step 1
            self._log("Step 1/4 - Creating OctoPrint backup ZIP...")
            zip_path = self._trigger_octoprint_backup()
            self._log("ZIP created : {} ({:.1f} MB)".format(
                os.path.basename(zip_path),
                os.path.getsize(zip_path) / 1_048_576,
            ))

            # Step 2
            self._log("Step 2/4 - Transferring to NAS...")
            if transfer_mode == "smbclient":
                destination = self._transfer_smbclient(zip_path, server_name, timestamp)
            else:
                raise RuntimeError("Unknown transfer_mode: '{}'".format(transfer_mode))

            # Step 3
            self._log("Step 3/4 - Pruning local OctoPrint ZIPs...")
            self._prune_local_zips()

            # Step 4
            if self._get_bool("retention_enabled"):
                self._log("Step 4/4 - Applying GFS retention on NAS...")
                self._apply_retention(server_name, transfer_mode)
            else:
                self._log("Step 4/4 - Retention disabled, skipping.")

            elapsed = int((datetime.datetime.now() - start_time).total_seconds())
            self._log("=" * 60)
            self._log("Backup completed successfully in {}s.".format(elapsed))
            self._log("=" * 60)

            self._copy_log_to_destination(
                destination,
                include_snapshot_log=self._get_bool("copy_log_to_nas")
            )

            self._set_status("success", "Completed in {}s.".format(elapsed))

        except Exception as exc:
            self._log("BACKUP FAILED: {}".format(exc), "ERROR")
            self._log(traceback.format_exc(), "DEBUG")
            self._set_status("failed", str(exc))
        finally:
            self._backup_running = False
            self._current_run_entries = None

    # -- Step 1 ----------------------------------------------------------------

    def _trigger_octoprint_backup(self):
        backup_helpers = self._plugin_manager.get_helpers("backup", "create_backup")
        if not backup_helpers or "create_backup" not in backup_helpers:
            raise RuntimeError(
                "OctoPrint backup helper not found - make sure bundled backup plugin is enabled."
            )
        create_backup = backup_helpers["create_backup"]

        excludes = []
        if self._get_bool("exclude_uploads"):
            excludes.append("uploads")
        if self._get_bool("exclude_timelapse"):
            excludes.append("timelapse")

        self._log("  Excludes: {}".format(excludes or "none"))

        backup_dir = self._get_octoprint_backup_dir()
        os.makedirs(backup_dir, exist_ok=True)
        before = set(glob.glob(os.path.join(backup_dir, "*.zip")))
        trigger_ts = time.time()

        self._backup_created_path = None
        self._backup_created_event.clear()

        try:
            kwargs = {}
            if excludes:
                kwargs["exclude"] = excludes
            try:
                result = create_backup(**kwargs)
            except TypeError:
                if excludes:
                    self._log(
                        "  Backup helper exclude arg unsupported, retrying without excludes.",
                        "WARNING"
                    )
                result = create_backup()
        except Exception as exc:
            raise RuntimeError("OctoPrint backup plugin raised: {}".format(exc))

        if result and isinstance(result, str) and os.path.isfile(result):
            return result

        # OctoPrint's bundled backup plugin always creates the ZIP
        # asynchronously in a background thread (create_backup() itself
        # returns None) and fires "plugin_backup_backup_created" once done -
        # wait on that via on_event() instead of blind polling, so we're not
        # capped at a fixed timeout for large/slow backups.
        if self._backup_created_event.wait(timeout=600):
            path = self._backup_created_path
            if path and os.path.isfile(path):
                return path

        # Fallback for OctoPrint versions/setups where that event doesn't
        # fire: poll for a new ZIP appearing in the backup folder.
        deadline = time.time() + 180
        while time.time() < deadline:
            if (
                self._backup_created_event.is_set()
                and self._backup_created_path
                and os.path.isfile(self._backup_created_path)
            ):
                return self._backup_created_path

            after   = set(glob.glob(os.path.join(backup_dir, "*.zip")))
            new_zip = after - before
            if new_zip:
                return max(new_zip, key=os.path.getmtime)

            all_zips = sorted(
                glob.glob(os.path.join(backup_dir, "*.zip")),
                key=os.path.getmtime, reverse=True
            )
            if all_zips and os.path.getmtime(all_zips[0]) >= trigger_ts - 1:
                return all_zips[0]
            time.sleep(2)

        raise RuntimeError("No new backup ZIP detected after triggering OctoPrint backup.")

    # -- Step 2a ---------------------------------------------------------------

    def _transfer_local(self, zip_path, server_name, timestamp):
        base     = self._resolve_vars(
            self._settings.get(["local_path"]) or "/mnt/octoprint_backup"
        )
        snap_dir = os.path.join(base, server_name, timestamp)
        self._log("  Local snap dir: {}".format(snap_dir))
        os.makedirs(snap_dir, exist_ok=True)

        dest = os.path.join(snap_dir, os.path.basename(zip_path))
        shutil.copy2(zip_path, dest)
        self._log("  ZIP -> {}".format(dest))

        if self._get_bool("system_backup_enabled"):
            self._backup_system_files_local(snap_dir)
        self._write_metadata_file(
            os.path.join(snap_dir, "_backup_info.txt"),
            zip_path, timestamp, server_name
        )

        latest = os.path.join(base, server_name, "latest")
        if os.path.islink(latest) or os.path.exists(latest):
            try:
                os.remove(latest)
            except Exception:
                pass
        try:
            os.symlink(snap_dir, latest)
        except Exception as exc:
            self._log("  Could not update 'latest' symlink: {}".format(exc), "WARNING")

        self._log("  Local transfer complete.")
        return {
            "mode": "local",
            "path": snap_dir,
            "parent": os.path.join(base, server_name),
            "zip_name": os.path.basename(zip_path),
            "timestamp": timestamp,
        }

    def _backup_system_files_local(self, snap_dir):
        items   = self._get_system_items()
        sys_dir = os.path.join(snap_dir, "system_files")
        copied  = 0
        for item in items:
            if not os.path.exists(item):
                self._log("  [system] Not found: {}".format(item), "WARNING")
                continue
            rel  = item.lstrip("/")
            dest = os.path.join(sys_dir, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            try:
                if os.path.isdir(item):
                    try:
                        shutil.copytree(item, dest, dirs_exist_ok=True)
                    except TypeError:
                        if os.path.exists(dest):
                            shutil.rmtree(dest)
                        shutil.copytree(item, dest)
                else:
                    shutil.copy2(item, dest)
                copied += 1
            except Exception as exc:
                self._log("  [system] Failed {}: {}".format(item, exc), "WARNING")
        self._log("  System files: {} item(s) copied.".format(copied))

    # -- Step 2b ---------------------------------------------------------------

    def _transfer_smbclient(self, zip_path, server_name, timestamp):
        subdir      = self._get_smb_subdir()
        remote_snap = "{}/{}/{}".format(subdir, server_name, timestamp)
        self._log("  Remote snap path: {}".format(remote_snap))

        self._smb_mkdir_p(remote_snap)

        remote_zip = "{}/{}".format(remote_snap, os.path.basename(zip_path))
        self._log("  Uploading ZIP -> {}".format(remote_zip))
        rc, out, err = self._smb_exec(
            "put \"{}\" \"{}\"".format(zip_path, remote_zip),
            timeout=self._transfer_timeout(os.path.getsize(zip_path)),
        )
        if rc != 0:
            raise RuntimeError(
                "smbclient upload failed (exit {}): {}".format(rc, err.strip())
            )
        self._log("  ZIP upload OK.")
        self._verify_remote_zip(zip_path, remote_zip)

        if self._get_bool("system_backup_enabled"):
            self._backup_system_files_smbclient(remote_snap)
        meta = self._build_metadata_text(zip_path, timestamp, server_name)
        self._upload_temp_file_smbclient(
            lambda f: open(f, "w").write(meta) or None,
            "{}/_backup_info.txt".format(remote_snap),
            suffix=".txt",
        )
        self._log("  SMB transfer complete.")
        return {
            "mode": "smbclient",
            "path": remote_snap,
            "parent": "{}/{}".format(subdir, server_name),
            "zip_name": os.path.basename(zip_path),
            "timestamp": timestamp,
        }

    def _copy_log_to_destination(self, destination, include_snapshot_log=False):
        if not destination:
            return
        log_name = self._zip_to_log_name(destination.get("zip_name"))
        run_log_text = self._build_run_log_text()
        monthly_append_text = self._build_monthly_append_text(destination.get("timestamp"))

        if destination.get("mode") == "local":
            if include_snapshot_log:
                self._write_log_file(os.path.join(destination["path"], log_name), run_log_text)
            self._append_local_text_file(
                os.path.join(destination["parent"], self._monthly_log_name(destination.get("timestamp"))),
                monthly_append_text
            )
            if include_snapshot_log:
                self._log("  Final log copied to local snapshot and monthly root log.")
            else:
                self._log("  Monthly root log updated (snapshot log disabled).")
            return
        if destination.get("mode") == "smbclient":
            if include_snapshot_log:
                self._upload_temp_file_smbclient(
                    lambda f: self._write_log_file(f, run_log_text),
                    "{}/{}".format(destination["path"], log_name),
                    suffix=".log",
                )
            self._append_text_file_smbclient(
                "{}/{}".format(
                    destination["parent"],
                    self._monthly_log_name(destination.get("timestamp"))
                ),
                monthly_append_text
            )
            if include_snapshot_log:
                self._log("  Final log uploaded to SMB snapshot and monthly root log.")
            else:
                self._log("  Monthly root log updated on SMB (snapshot log disabled).")
            return

    @staticmethod
    def _zip_to_log_name(zip_name):
        if not zip_name:
            return "backup.log"
        if zip_name.lower().endswith(".zip"):
            return zip_name[:-4] + ".log"
        return zip_name + ".log"

    @staticmethod
    def _monthly_log_name(timestamp):
        if timestamp and len(timestamp) >= 7:
            return "nasbackup-{}.log".format(timestamp[:7])
        return "nasbackup-current.log"

    def _build_run_log_text(self):
        entries = self._current_run_entries or list(self._log_entries)
        return "\n".join(entries) + "\n"

    def _build_monthly_append_text(self, timestamp):
        sep = "=" * 78
        hdr = [
            sep,
            "NAS Backup run {}".format(timestamp or datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")),
            sep,
        ]
        return "\n".join(hdr) + "\n" + self._build_run_log_text() + "\n"

    @staticmethod
    def _append_local_text_file(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            f.write(text)

    def _append_text_file_smbclient(self, remote_path, text):
        fd, local = tempfile.mkstemp(prefix="nasbackup_append_", suffix=".log")
        os.close(fd)
        try:
            # Fetch current file if it exists; ignore errors when not found.
            self._smb_exec("get \"{}\" \"{}\"".format(remote_path, local))
            with open(local, "a") as f:
                f.write(text)
            rc, out, err = self._smb_exec("put \"{}\" \"{}\"".format(local, remote_path))
            if rc != 0:
                self._log("  Could not append monthly SMB log: {}".format(err.strip()), "WARNING")
        finally:
            try:
                os.unlink(local)
            except Exception:
                pass

    def _backup_system_files_smbclient(self, remote_snap):
        items    = self._get_system_items()
        existing = [x for x in items if os.path.exists(x)]
        if not existing:
            self._log("  [system] No items found.", "WARNING")
            return
        fd, tar_path = tempfile.mkstemp(prefix="nasbackup_sys_", suffix=".tar.gz")
        os.close(fd)
        try:
            result = subprocess.run(
                ["tar", "-czf", tar_path] + existing,
                capture_output=True, text=True, timeout=300
            )
            # tar exits 1 (file changed while reading) or 2 (e.g. a file not
            # readable by this user) but still writes everything else - only
            # give up if no archive was produced.
            if result.returncode != 0:
                if result.returncode in (1, 2) and os.path.getsize(tar_path) > 0:
                    self._log("  [system] tar warning (partial archive): {}".format(
                        result.stderr.strip()), "WARNING")
                else:
                    self._log("  [system] tar failed: {}".format(result.stderr.strip()), "WARNING")
                    return
            remote_tar = "{}/system_backup.tar.gz".format(remote_snap)
            rc, out, err = self._smb_exec(
                "put \"{}\" \"{}\"".format(tar_path, remote_tar),
                timeout=self._transfer_timeout(os.path.getsize(tar_path)),
            )
            if rc != 0:
                self._log("  [system] Upload failed: {}".format(err.strip()), "WARNING")
            else:
                self._log("  System files: {:.1f} MB uploaded.".format(
                    os.path.getsize(tar_path) / 1_048_576
                ))
        finally:
            try:
                os.unlink(tar_path)
            except Exception:
                pass

    def _verify_remote_zip(self, zip_path, remote_zip):
        """Check the uploaded ZIP on the NAS. Raises RuntimeError on mismatch."""
        check_size = self._get_bool("verify_upload_size")
        check_zip  = self._get_bool("verify_upload_zip")
        if not check_size and not check_zip:
            self._log("  NAS verification disabled, skipping.")
            return
        local_size = os.path.getsize(zip_path)

        if check_size:
            remote_size = self._smb_remote_size(remote_zip)
            if remote_size is None:
                raise RuntimeError(
                    "NAS verification failed: could not read size of {}".format(remote_zip)
                )
            if remote_size != local_size:
                raise RuntimeError(
                    "NAS verification failed: size on NAS {} bytes, local {} bytes".format(
                        remote_size, local_size)
                )
            self._log("  Verify size  : OK ({} bytes on NAS).".format(remote_size))

        if check_zip:
            # Stream the NAS copy back through a hash instead of saving it,
            # so the check costs no SD card writes or free space.
            local_hash = self._sha256_file(zip_path)
            remote_hash, remote_bytes, err = self._smb_stream_sha256(
                remote_zip, timeout=self._transfer_timeout(local_size))
            if remote_hash is None:
                raise RuntimeError(
                    "NAS verification failed: could not read back {}: {}".format(
                        remote_zip, err)
                )
            if remote_bytes != local_size or remote_hash != local_hash:
                raise RuntimeError(
                    "NAS verification failed: NAS copy differs from local ZIP "
                    "({} of {} bytes read back, checksum {})".format(
                        remote_bytes, local_size,
                        "match" if remote_hash == local_hash else "mismatch")
                )
            self._log("  Verify data  : OK (SHA-256 {}...).".format(remote_hash[:16]))
            # NAS copy is byte-identical, so testing the local ZIP tests it too.
            try:
                with zipfile.ZipFile(zip_path) as zf:
                    bad = zf.testzip()
                    count = len(zf.infolist())
            except (zipfile.BadZipFile, OSError) as exc:
                raise RuntimeError("NAS verification failed: ZIP is unreadable: {}".format(exc))
            if bad is not None:
                raise RuntimeError(
                    "NAS verification failed: ZIP member '{}' is corrupt".format(bad)
                )
            self._log("  Verify ZIP   : OK ({} entries, CRC checked).".format(count))

    @staticmethod
    def _sha256_file(path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1_048_576), b""):
                h.update(chunk)
        return h.hexdigest()

    def _upload_temp_file_smbclient(self, write_fn, remote_path, suffix=".tmp"):
        fd, local = tempfile.mkstemp(prefix="nasbackup_", suffix=suffix)
        os.close(fd)
        try:
            write_fn(local)
            self._smb_exec("put \"{}\" \"{}\"".format(local, remote_path))
        finally:
            try:
                os.unlink(local)
            except Exception:
                pass

    # -- Step 3 ----------------------------------------------------------------

    def _prune_local_zips(self):
        keep = int(self._settings.get(["local_keep_count"]) or 5)
        if keep <= 0:
            self._log("  local_keep_count=0 - skipping prune.")
            return
        backup_dir = self._get_octoprint_backup_dir()
        zips = sorted(
            glob.glob(os.path.join(backup_dir, "*.zip")),
            key=os.path.getmtime, reverse=True
        )
        self._log("  Local ZIPs: {} present, keeping last {}.".format(len(zips), keep))
        for old in zips[keep:]:
            try:
                os.unlink(old)
                self._log("  Deleted: {}".format(os.path.basename(old)))
            except Exception as exc:
                self._log("  Could not delete {}: {}".format(old, exc), "WARNING")

    # -- Step 4 ----------------------------------------------------------------

    def _apply_retention(self, server_name, transfer_mode):
        if transfer_mode == "local":
            base      = self._resolve_vars(
                self._settings.get(["local_path"]) or "/mnt/octoprint_backup"
            )
            snap_base = os.path.join(base, server_name)
            if not os.path.isdir(snap_base):
                self._log("  Snapshot dir not found: {}".format(snap_base))
                return
            snapshots = [
                d for d in os.listdir(snap_base)
                if os.path.isdir(os.path.join(snap_base, d))
                and re.match(r"^\d{4}-\d{2}-\d{2}_\d{6}$", d)
            ]
            self._log("  Found {} snapshot(s) to evaluate.".format(len(snapshots)))
            to_delete = self._gfs_calculate_deletions(snapshots)
            self._log("  Will delete {} snapshot(s).".format(len(to_delete)))
            for snap in sorted(to_delete):
                self._log("  Pruning: {}".format(snap))
                shutil.rmtree(os.path.join(snap_base, snap), ignore_errors=True)

        elif transfer_mode == "smbclient":
            subdir           = self._get_smb_subdir()
            remote_snap_base = "{}/{}".format(subdir, server_name)
            snapshots        = self._smb_list_subdirs(remote_snap_base)
            self._log("  Found {} remote snapshot(s).".format(len(snapshots)))
            to_delete = self._gfs_calculate_deletions(snapshots)
            self._log("  Will delete {} remote snapshot(s).".format(len(to_delete)))
            for snap in sorted(to_delete):
                self._log("  Pruning remote: {}".format(snap))
                rc, out, err = self._smb_exec(
                    "deltree \"{}\"".format("{}/{}".format(remote_snap_base, snap))
                )
                if rc != 0:
                    self._log("    deltree failed: {}".format(err.strip()), "WARNING")

        self._log("  Retention applied.")

    def _get_keep_count(self, key, default):
        """Snapshots to keep for a tier. 0 turns it off, unset/empty is the default."""
        val = self._settings.get([key])
        if val is None or val == "":
            return default
        return max(0, int(val))

    def _gfs_calculate_deletions(self, snapshot_names):
        keep_daily   = self._get_keep_count("keep_daily", 7)
        keep_weekly  = self._get_keep_count("keep_weekly", 8)
        keep_monthly = self._get_keep_count("keep_monthly", 12)
        keep_yearly  = self._get_keep_count("keep_yearly", 5)

        now     = datetime.datetime.now()
        to_keep = set()
        seen_daily = set()
        seen_wk = set()
        seen_mo = set()
        seen_yr = set()
        parsed  = []

        for name in snapshot_names:
            m = re.match(r"^(\d{4})-(\d{2})-(\d{2})_(\d{2})(\d{2})(\d{2})$", name)
            if m:
                try:
                    parsed.append((datetime.datetime(
                        int(m.group(1)), int(m.group(2)), int(m.group(3)),
                        int(m.group(4)), int(m.group(5)), int(m.group(6)),
                    ), name))
                except ValueError:
                    to_keep.add(name)
            else:
                to_keep.add(name)

        parsed.sort(reverse=True)

        # Never delete the newest snapshot, even if every tier is 0 or it is
        # older than all windows - otherwise no backup would be left.
        if parsed:
            to_keep.add(parsed[0][1])

        for dt, name in parsed:
            age_days = (now - dt).days
            if age_days < 0:
                age_days = 0

            # Daily: keep newest snapshot per calendar day.
            if age_days < keep_daily:
                key = dt.strftime("%Y-%m-%d")
                if key not in seen_daily:
                    seen_daily.add(key)
                    to_keep.add(name)
                continue

            age_weeks = age_days // 7
            if age_weeks < keep_weekly:
                key = "{}-W{:02d}".format(*dt.isocalendar()[:2])
                if key not in seen_wk:
                    seen_wk.add(key)
                    to_keep.add(name)
                continue

            age_months = age_days // 30
            if age_months < keep_monthly:
                key = "{}-{:02d}".format(dt.year, dt.month)
                if key not in seen_mo:
                    seen_mo.add(key)
                    to_keep.add(name)
                continue

            age_years = age_days // 365
            if age_years < keep_yearly:
                key = str(dt.year)
                if key not in seen_yr:
                    seen_yr.add(key)
                    to_keep.add(name)
                continue

        return {name for _, name in parsed} - to_keep

    # -- SMB helpers -----------------------------------------------------------

    def _smb_write_creds(self):
        fd, cred_file = tempfile.mkstemp(prefix="nasbackup_creds_")
        os.close(fd)
        os.chmod(cred_file, 0o600)
        with open(cred_file, "w") as cf:
            cf.write("username={}\n".format(
                self._settings.get(["smb_username"]) or "guest"))
            cf.write("password={}\n".format(
                self._settings.get(["smb_password"]) or ""))
            domain = self._settings.get(["smb_domain"])
            if domain:
                cf.write("domain={}\n".format(domain))
        return cred_file

    @staticmethod
    def _transfer_timeout(size):
        """Seconds allowed for a file transfer: 10 min, or 256 KiB/s if longer."""
        return max(600, size // 262_144)

    def _get_smb_subdir(self):
        """Return the target folder; raises RuntimeError if it is unsafe.

        The path ends up inside smbclient's command string, where a quote or
        semicolon would start another smbclient command.
        """
        subdir = self._resolve_vars(self._settings.get(["smb_subdir"]) or "OctoPrint")
        if re.search(r'[";\x00-\x1f\x7f]', subdir):
            raise RuntimeError(INVALID_SUBDIR_MESSAGE)
        return subdir

    @staticmethod
    def _smb_encrypt_args():
        """Arguments that make smbclient refuse unencrypted connections.

        Samba 4.15 replaced -e. The new --client-protection=encrypt is not
        used because 4.13 (Debian 11) accepts it but doesn't encrypt.
        """
        try:
            out = subprocess.run(
                ["smbclient", "--version"], capture_output=True, text=True, timeout=10
            ).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        m = re.search(r"(\d+)\.(\d+)", out)
        if m and (int(m.group(1)), int(m.group(2))) < (4, 15):
            return ["-e"]
        return ["--option=client smb encrypt=required"]

    def _smb_args(self, cred_file, command):
        host  = self._settings.get(["smb_host"])  or ""
        share = self._settings.get(["smb_share"]) or ""
        unc   = "//{}/{}".format(host.strip("/"), share.strip("/"))
        smb_proto = "SMB3" if (
            self._settings.get(["smb_version"]) or "3.0"
        ).startswith("3") else "SMB2"
        encrypt = self._smb_encrypt_args() if self._get_bool("smb_encrypt") else []
        return ["smbclient", unc, "-A", cred_file,
                "--option=client min protocol=SMB2",
                "-m", smb_proto] + encrypt + ["-c", command]

    def _smb_exec(self, command, timeout=120):
        cred_file = self._smb_write_creds()
        try:
            result = subprocess.run(
                self._smb_args(cred_file, command),
                capture_output=True, text=True, timeout=timeout
            )
            return result.returncode, result.stdout, result.stderr
        except FileNotFoundError:
            return 127, "", "smbclient not found - install: sudo apt install smbclient"
        finally:
            try:
                os.unlink(cred_file)
            except Exception:
                pass

    def _smb_stream_sha256(self, remote_path, timeout=600):
        """Read a remote file via 'get <file> -' (stdout) and hash it.

        Returns (hexdigest, byte_count, error) - hexdigest is None on failure.
        """
        cred_file = self._smb_write_creds()
        proc = None
        try:
            proc = subprocess.Popen(
                self._smb_args(cred_file, "get \"{}\" -".format(remote_path)),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            # Kill smbclient if it hangs; read() below then returns EOF.
            timer = threading.Timer(timeout, proc.kill)
            timer.start()
            # Drain stderr in the background so a chatty smbclient can't block.
            err_chunks = []
            err_thread = threading.Thread(
                target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
            err_thread.start()
            h = hashlib.sha256()
            total = 0
            try:
                for chunk in iter(lambda: proc.stdout.read(1_048_576), b""):
                    h.update(chunk)
                    total += len(chunk)
                rc = proc.wait()
            finally:
                timer.cancel()
            err_thread.join(5)
            err = b"".join(err_chunks).decode("utf-8", "replace").strip()
            if rc != 0:
                return None, total, "exit {}: {}".format(rc, err)
            return h.hexdigest(), total, ""
        except FileNotFoundError:
            return None, 0, "smbclient not found"
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
            try:
                os.unlink(cred_file)
            except Exception:
                pass

    def _smb_remote_size(self, remote_path):
        """Return the size in bytes of a file on the share, or None."""
        rc, out, err = self._smb_exec("allinfo \"{}\"".format(remote_path))
        if rc == 0:
            m = re.search(r"stream:\s*\[::\$DATA\],\s*(\d+)\s+bytes", out)
            if m:
                return int(m.group(1))
        # Fallback: parse the 'ls' line "<name>  A  <size>  <date>".
        name = remote_path.replace("\\", "/").rsplit("/", 1)[-1]
        rc, out, err = self._smb_exec("ls \"{}\"".format(remote_path))
        if rc != 0:
            return None
        for line in out.splitlines():
            stripped = line.strip()
            if stripped.startswith(name):
                m = re.match(r"\s+[A-Za-z]*\s+(\d+)\s", stripped[len(name):])
                if m:
                    return int(m.group(1))
        return None

    def _smb_mkdir_p(self, path):
        parts   = [p for p in path.replace("\\", "/").split("/") if p]
        current = ""
        for part in parts:
            current = "{}/{}".format(current, part) if current else part
            self._smb_exec("mkdir \"{}\"".format(current))

    def _smb_list_subdirs(self, remote_path):
        rc, out, err = self._smb_exec("cd \"{}\"; ls".format(remote_path))
        dirs = []
        if rc != 0:
            return dirs
        for line in out.splitlines():
            m = re.match(r"^\s*(\S+)\s+D\s+", line)
            if m:
                name = m.group(1)
                if name not in (".", ".."):
                    dirs.append(name)
        return dirs

    # -- Test connection -------------------------------------------------------

    def _test_connection(self):
        self._plugin_log("Test connection: mode=smbclient")
        if not shutil.which("smbclient"):
            return {
                "success": False,
                "message": (
                    "smbclient is required on the OctoPrint host. "
                    "Install with: {}".format(self._suggest_install_command())
                ),
            }
        self._plugin_log(
            "Test SMB: host={} share={}".format(
                self._settings.get(["smb_host"]),
                self._settings.get(["smb_share"]),
            )
        )
        try:
            self._get_smb_subdir()
        except RuntimeError as exc:
            return {"success": False, "message": str(exc)}
        rc, out, err = self._smb_exec("ls")
        self._plugin_log("SMB test result: rc={} err={}".format(rc, err.strip()[:100]))
        if rc == 0:
            return {"success": True, "message": "SMB connection successful."}
        detail = (err or out or "unknown error").strip().splitlines()[0]
        return {"success": False, "message": "SMB failed: {}".format(detail)}

    # -- Utility helpers -------------------------------------------------------

    def _get_server_name(self):
        auto = self._get_bool("server_name_auto")
        self._log("  server_name_auto={} (raw value='{}')".format(
            auto, self._settings.get(["server_name_auto"])
        ))
        if auto:
            try:
                name = self._settings.global_get(["appearance", "name"])
                if name and name.strip():
                    self._log("  Using OctoPrint appearance name: {}".format(name.strip()))
                    return self._sanitize_name(name.strip())
            except Exception:
                pass
            try:
                h = socket.gethostname()
                self._log("  Using hostname: {}".format(h))
                return self._sanitize_name(h)
            except Exception:
                pass
            return "OctoPrint"
        name = self._settings.get(["server_name_manual"]) or "OctoPrint"
        self._log("  Using manual server name: {}".format(name))
        return self._sanitize_name(name)

    def _force_smb_mode(self):
        mode = self._settings.get(["transfer_mode"])
        if mode != "smbclient":
            self._settings.set(["transfer_mode"], "smbclient")
            self._settings.save()
            self._plugin_log("Migrated transfer_mode '{}' -> 'smbclient'.".format(mode))

    def _get_transfer_mode(self):
        # SMB-only plugin behavior.
        return "smbclient"

    def _detect_startup_kind(self):
        """
        Best-effort startup source detection:
        - octoprint_restart: same boot_id as previous run
        - system_restart: boot changed and there was a recent graceful shutdown marker
        - cold_boot: boot changed and no recent graceful shutdown marker
        """
        state = self._read_startup_state()
        current_boot_id = self._get_boot_id()
        try:
            prev_boot_id = state.get("boot_id")
            if prev_boot_id and prev_boot_id == current_boot_id:
                return "octoprint_restart"

            last_shutdown_ts = float(state.get("last_shutdown_ts") or 0)
            last_shutdown_boot_id = state.get("last_shutdown_boot_id")
            if (
                last_shutdown_ts > 0
                and (time.time() - last_shutdown_ts) < 900
                and prev_boot_id
                and last_shutdown_boot_id == prev_boot_id
            ):
                return "system_restart"
            return "cold_boot"
        except Exception:
            return "unknown"

    @staticmethod
    def _get_boot_id():
        try:
            with open("/proc/sys/kernel/random/boot_id", "r") as f:
                return f.read().strip()
        except Exception:
            return None

    def _startup_state_path(self):
        return os.path.join(self.get_plugin_data_folder(), "startup_state.json")

    def _read_startup_state(self):
        path = self._startup_state_path()
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, "r") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_startup_state(self, updates):
        try:
            os.makedirs(self.get_plugin_data_folder(), exist_ok=True)
            data = self._read_startup_state()
            data.update(updates or {})
            with open(self._startup_state_path(), "w") as f:
                json.dump(data, f)
        except Exception as exc:
            self._plugin_log("Could not persist startup state: {}".format(exc))

    def _suggest_install_command(self):
        if shutil.which("apt-get") or shutil.which("apt"):
            return "sudo apt install smbclient"
        if shutil.which("dnf"):
            return "sudo dnf install samba-client"
        if shutil.which("yum"):
            return "sudo yum install samba-client"
        if shutil.which("zypper"):
            return "sudo zypper install samba-client"
        if shutil.which("pacman"):
            return "sudo pacman -S smbclient"
        return "Install smbclient with your distro package manager"

    @staticmethod
    def _sanitize_name(name):
        name = re.sub(r"\s+", "_", name)
        name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
        name = re.sub(r"_+", "_", name).strip("_")
        return name or "OctoPrint"

    def _get_octoprint_backup_dir(self):
        return os.path.join(self._settings.global_get_basefolder("data"), "backup")

    def _get_system_items(self):
        raw = self._settings.get(["system_backup_items"]) or ""
        return [x.strip() for x in raw.splitlines() if x.strip()]

    def _write_log_file(self, path, text=None):
        with open(path, "w", encoding="utf-8") as f:
            if text is not None:
                f.write(text)
            else:
                for entry in self._log_entries:
                    f.write(entry + "\n")

    def _write_metadata_file(self, path, zip_path, timestamp, server_name):
        with open(path, "w", encoding="utf-8") as f:
            f.write(self._build_metadata_text(zip_path, timestamp, server_name))

    def _build_metadata_text(self, zip_path, timestamp, server_name):
        try:
            zip_size = "{:.2f} MB".format(os.path.getsize(zip_path) / 1_048_576)
        except Exception:
            zip_size = "?"
        return "\n".join([
            "OctoPrint-NASBackup metadata",
            "=" * 40,
            "Timestamp    : {}".format(timestamp),
            "Hostname     : {}".format(socket.gethostname()),
            "Server name  : {}".format(server_name),
            "Plugin ver   : {}".format(self._plugin_version),
            "ZIP file     : {}".format(os.path.basename(zip_path)),
            "ZIP size     : {}".format(zip_size),
            "Transfer mode: {}".format(self._settings.get(["transfer_mode"])),
            "Excludes     : uploads={} timelapse={}".format(
                self._get_bool("exclude_uploads"),
                self._get_bool("exclude_timelapse"),
            ),
            "Retention    : daily={} weekly={} monthly={} yearly={}".format(
                self._settings.get(["keep_daily"]),
                self._settings.get(["keep_weekly"]),
                self._settings.get(["keep_monthly"]),
                self._settings.get(["keep_yearly"]),
            ),
        ]) + "\n"

    # -- Logging ---------------------------------------------------------------

    def _log(self, message, level="INFO"):
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = "[{}] [{}] {}".format(ts, level, message)
        self._log_entries.append(line)
        if self._current_run_entries is not None:
            self._current_run_entries.append(line)
        if level == "ERROR":
            self._logger.error(message)
        elif level == "WARNING":
            self._logger.warning(message)
        elif level == "DEBUG":
            self._logger.debug(message)
        else:
            self._logger.info(message)

    def _plugin_log(self, message):
        """Logs to octoprint.log only (not the in-UI log buffer)."""
        self._logger.info(message)

    def _set_status(self, status, message):
        self._last_status = {
            "status":  status,
            "message": message,
            "time":    datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._plugin_manager.send_plugin_message(
            self._identifier,
            {
                "event": "backup_status",
                "status": self._last_status["status"],
                "message": self._last_status["message"],
                "time": self._last_status["time"],
            },
        )


# -- Plugin registration -------------------------------------------------------

__plugin_name__         = "NAS Backup"
__plugin_identifier__   = "nasbackup"
__plugin_pythoncompat__ = ">=3.7,<4"
__plugin_version__      = "0.3.30"
__plugin_description__  = (
    "Automated OctoPrint backups to a NAS over SMB - "
    "scheduled (daily/weekly/monthly), GFS retention."
)
__plugin_author__       = "KrX3D"
__plugin_url__          = "https://github.com/KrX3D/OctoPrint-NASBackup"
__plugin_license__      = "MIT"


def __plugin_load__():
    global __plugin_implementation__
    __plugin_implementation__ = NasBackupPlugin()

    global __plugin_hooks__
    __plugin_hooks__ = {
        "octoprint.plugin.softwareupdate.check_config":
            __plugin_implementation__.get_update_information,
    }
