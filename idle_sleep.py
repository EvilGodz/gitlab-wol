#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Idle Sleep Monitor

Monitors system idle time and puts the PC to sleep if idle for a specified duration.
Skips sleep if there are active SSH sessions.
test push
"""

import argparse
import logging
import subprocess
import time
from typing import List, Optional

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


class IdleSleepMonitor:
    """
    Monitors system idle time and triggers sleep when idle threshold is reached.

    Checks:
    - X11 idle time (if display available)
    - Active SSH sessions (blocks sleep)
    - Running GitLab runner jobs (optional)
    """

    def __init__(
        self, idle_minutes: int = 3, check_interval: int = 1, dry_run: bool = False
    ):
        self.idle_threshold_seconds = idle_minutes * 60
        self.check_interval = check_interval
        self.dry_run = dry_run
        self.idle_start_time: Optional[float] = None
        self.last_wake_time: float = time.time()  # Track when system last woke

    def get_gnome_idle_time(self) -> Optional[int]:
        """
        Get idle time from GNOME/Mutter via DBus (works on Wayland).
        Returns idle time in seconds, or None if not available.
        """
        try:
            result = subprocess.run(
                [
                    "gdbus",
                    "call",
                    "--session",
                    "--dest",
                    "org.gnome.Mutter.IdleMonitor",
                    "--object-path",
                    "/org/gnome/Mutter/IdleMonitor/Core",
                    "--method",
                    "org.gnome.Mutter.IdleMonitor.GetIdletime",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                # Output is like "(uint64 12345,)" - extract the number after "uint64 "
                output = result.stdout.strip()
                # Parse: (uint64 MILLISECONDS,)
                import re

                match = re.search(r"uint64\s+(\d+)", output)
                if match:
                    return int(match.group(1)) // 1000  # Convert ms to seconds
        except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
            pass
        return None

    def get_x11_idle_time(self) -> Optional[int]:
        """
        Get X11 idle time in seconds using xprintidle.
        Returns None if X11 is not available.
        """
        try:
            result = subprocess.run(
                ["xprintidle"], capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0:
                # xprintidle returns milliseconds
                return int(result.stdout.strip()) // 1000
        except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
            pass
        return None

    def get_tty_idle_times(self) -> List[int]:
        """
        Get idle times for all logged-in TTY sessions.
        Returns list of idle times in seconds.
        """
        idle_times = []
        try:
            # Use 'w' command to get user idle times
            result = subprocess.run(
                ["w", "-h"], capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0:
                for line in result.stdout.strip().split("\n"):
                    if not line:
                        continue
                    parts = line.split()
                    if len(parts) >= 4:
                        idle_str = parts[3]  # IDLE column
                        idle_seconds = self._parse_idle_time(idle_str)
                        if idle_seconds is not None:
                            idle_times.append(idle_seconds)
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass
        return idle_times

    def _parse_idle_time(self, idle_str: str) -> Optional[int]:
        """Parse idle time string from 'w' command (e.g., '5:30', '2days', '30s')."""
        try:
            # Handle special cases
            if idle_str == "." or idle_str == "?":
                return 0  # Currently active

            # Days format: '2days'
            if "days" in idle_str or "day" in idle_str:
                days = int(idle_str.replace("days", "").replace("day", ""))
                return days * 86400

            # Hours:minutes format: '5:30'
            if ":" in idle_str:
                if idle_str.count(":") == 1:
                    parts = idle_str.split(":")
                    if "m" in idle_str:
                        # minutes:seconds format
                        mins = int(parts[0].replace("m", ""))
                        secs = int(parts[1].replace("s", ""))
                        return mins * 60 + secs
                    else:
                        # hours:minutes or minutes:seconds
                        h_or_m = int(parts[0])
                        m_or_s = int(parts[1].rstrip("s").rstrip("m"))
                        # If first part > 59, treat as hours:mins
                        if h_or_m > 59:
                            return h_or_m * 3600 + m_or_s * 60
                        # Otherwise minutes:seconds
                        return h_or_m * 60 + m_or_s

            # Seconds only: '30s' or just '30'
            idle_str = idle_str.rstrip("s").rstrip("m")
            return int(float(idle_str))

        except (ValueError, IndexError):
            return None

    def has_active_ssh_sessions(self) -> bool:
        """Check if there are any active SSH sessions."""
        try:
            # Method 1: Check for sshd child processes (actual SSH sessions)
            result = subprocess.run(
                ["pgrep", "-a", "sshd"], capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0:
                lines = result.stdout.strip().split("\n")
                # Filter for actual session processes (those with @pts or user sessions)
                for line in lines:
                    if "@" in line or "notty" in line:
                        logger.debug(f"SSH session detected: {line}")
                        return True

            # Method 2: Check 'who' for pts sessions from SSH
            result = subprocess.run(["who"], capture_output=True, text=True, timeout=5)
            if result.returncode == 0:
                for line in result.stdout.strip().split("\n"):
                    if not line:
                        continue
                    # SSH sessions typically show IP in parentheses
                    if "(" in line and ")" in line:
                        # Extract what's in parentheses
                        start = line.rfind("(")
                        end = line.rfind(")")
                        source = line[start + 1 : end]
                        # Skip local sessions (not SSH)
                        local_patterns = (
                            ":",  # X11 display like :0, :1
                            "tty",  # local TTY
                            "seat",  # systemd seat
                            "login screen",  # GDM login screen
                            "console",  # local console
                        )
                        if source and not any(
                            source.lower().startswith(p) for p in local_patterns
                        ):
                            # Likely an IP or remote hostname
                            logger.debug(f"SSH session from: {source}")
                            return True

        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass

        return False

    def has_active_gitlab_runner_jobs(self) -> bool:
        """Check if gitlab-runner is currently executing a job."""
        try:
            result = subprocess.run(
                ["pgrep", "-f", "gitlab-runner"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode != 0:
                return False

            runner_pids = [
                pid.strip() for pid in result.stdout.splitlines() if pid.strip()
            ]
            if not runner_pids:
                return False

            for pid in runner_pids:
                child_proc = subprocess.run(
                    ["ps", "--ppid", pid, "-o", "pid=,comm=,args="],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if child_proc.returncode != 0:
                    continue

                for line in child_proc.stdout.strip().splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    parts = line.split(None, 2)
                    if len(parts) < 2:
                        continue
                    args = parts[2] if len(parts) >= 3 else parts[1]
                    if "gitlab-runner" in args:
                        continue
                    logger.debug(f"Active GitLab job detected (PID {parts[0]}): {args}")
                    return True
        except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
            logger.debug("Failed to inspect gitlab-runner processes", exc_info=True)
        return False

    def get_system_idle_time(self) -> int:
        """
        Get the effective system idle time in seconds.
        Returns the minimum idle time across all input sources.
        """
        idle_times = []

        # Try GNOME/Wayland idle time first (most accurate for desktop)
        gnome_idle = self.get_gnome_idle_time()
        if gnome_idle is not None:
            idle_times.append(gnome_idle)
            logger.debug(f"GNOME idle time: {gnome_idle}s")

        # Try X11 idle time (fallback for X11 sessions)
        x11_idle = self.get_x11_idle_time()
        if x11_idle is not None:
            idle_times.append(x11_idle)
            logger.debug(f"X11 idle time: {x11_idle}s")

        # Get TTY idle times
        tty_idles = self.get_tty_idle_times()
        if tty_idles:
            min_tty = min(tty_idles)
            idle_times.append(min_tty)
            logger.debug(f"TTY idle times: {tty_idles}, min: {min_tty}s")

        # If no idle times could be determined, use tracking-based idle
        if not idle_times:
            if self.idle_start_time is None:
                self.idle_start_time = time.time()
            return int(time.time() - self.idle_start_time)

        self.idle_start_time = None
        idle_time = min(idle_times)

        # Cap idle time to time since last wake (prevents stale values after sleep)
        time_since_wake = int(time.time() - self.last_wake_time)
        if idle_time > time_since_wake:
            logger.debug(
                f"Capping idle time {idle_time}s to time since wake {time_since_wake}s"
            )
            idle_time = time_since_wake

        return idle_time

    def trigger_sleep(self) -> bool:
        """Put the system to sleep."""
        logger.info("Triggering system sleep...")

        if self.dry_run:
            logger.info("[DRY RUN] Would execute sleep command")
            return True

        # Try different sleep methods
        sleep_commands = [
            ["systemctl", "suspend"],
            ["pm-suspend"],
            ["sudo", "pm-suspend"],
        ]

        for cmd in sleep_commands:
            try:
                result = subprocess.run(cmd, capture_output=True, timeout=30)
                if result.returncode == 0:
                    logger.info(f"Sleep triggered via: {' '.join(cmd)}")
                    return True
            except (subprocess.TimeoutExpired, FileNotFoundError):
                continue

        logger.error("Failed to trigger sleep - no working sleep command found")
        return False

    def should_sleep(self) -> tuple[bool, str]:
        """
        Determine if the system should sleep.
        Returns (should_sleep, reason).
        """
        # Check for SSH sessions first
        if self.has_active_ssh_sessions():
            return False, "Active SSH session detected"

        # Check for GitLab runner jobs
        if self.has_active_gitlab_runner_jobs():
            return False, "GitLab runner job in progress"

        # Check idle time
        idle_time = self.get_system_idle_time()
        if idle_time < self.idle_threshold_seconds:
            remaining = self.idle_threshold_seconds - idle_time
            return False, f"System idle for {idle_time}s (need {remaining}s more)"

        return (
            True,
            f"System idle for {idle_time}s (threshold: {self.idle_threshold_seconds}s)",
        )

    def run(self, once: bool = False) -> None:
        """Main monitoring loop."""
        logger.info(
            f"Starting idle sleep monitor "
            f"(threshold: {self.idle_threshold_seconds}s, "
            f"check interval: {self.check_interval}s)"
        )
        if self.dry_run:
            logger.info("DRY RUN mode - will not actually sleep")

        while True:
            try:
                should_sleep, reason = self.should_sleep()

                if should_sleep:
                    logger.info(f"Sleep triggered: {reason}")
                    self.trigger_sleep()
                    # After waking, reset idle tracking
                    self.last_wake_time = time.time()
                    logger.info("System woke up, resetting idle tracking")
                    time.sleep(60)  # Brief pause after wake
                else:
                    logger.info(f"Checking: {reason}")

            except Exception as e:
                logger.error(f"Error in monitoring loop: {e}")

            if once:
                break

            time.sleep(self.check_interval)


def main():
    parser = argparse.ArgumentParser(
        description="Monitor system idle time and sleep when idle"
    )
    parser.add_argument(
        "-m",
        "--idle-minutes",
        type=int,
        default=10,
        help="Minutes of idle time before sleeping (default: 10)",
    )
    parser.add_argument(
        "-i",
        "--interval",
        type=int,
        default=60,
        help="Check interval in seconds (default: 60)",
    )
    parser.add_argument("--once", action="store_true", help="Check once and exit")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not actually sleep, just log what would happen",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    monitor = IdleSleepMonitor(
        idle_minutes=args.idle_minutes,
        check_interval=args.interval,
        dry_run=args.dry_run,
    )

    try:
        monitor.run(once=args.once)
    except KeyboardInterrupt:
        logger.info("Shutting down...")


if __name__ == "__main__":
    main()
