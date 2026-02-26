#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitLab Job Checker with Wake-On-LAN

Polls GitLab for pending jobs and sends WOL to wake up runners.
"""

import argparse
import logging
import sys
import time
from configparser import ConfigParser
from pathlib import Path
from typing import Dict, List, Optional, Set

import requests

from wol import WakeOnLan

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


class GitLabWOL:
    """
    Monitors GitLab for pending jobs and wakes up runners via WOL.

    Config file format (gitlab_wol_config.ini):

        [gitlab]
        url = https://gitlab.example.com
        token = glpat-xxxxxxxxxxxx
        poll_interval = 30

        [runner:my-runner]
        mac = 00:11:22:33:44:55
        tags = docker,linux

        [runner:gpu-runner]
        mac = 00:11:22:33:44:66
        tags = gpu,cuda
    """

    CONFIG_FILE = "gitlab_wol_config.ini"

    def __init__(self, config_path: Optional[Path] = None):
        self.config_path = config_path or Path(__file__).parent / self.CONFIG_FILE
        self.gitlab_url: str = ""
        self.gitlab_token: str = ""
        self.poll_interval: int = 30
        self.runners: Dict[str, Dict] = {}  # runner_name -> {mac, tags}
        self.tag_to_runner: Dict[str, str] = {}  # tag -> runner_name
        self.woken_jobs: Set[int] = set()  # Track jobs we've already sent WOL for

        self.wol = WakeOnLan()
        self.wol.load_config()

    def load_config(self) -> bool:
        """Load configuration from file."""
        if not self.config_path.exists():
            logger.error(f"Config file not found: {self.config_path}")
            self._create_example_config()
            return False

        config = ConfigParser()
        config.read(self.config_path)

        # GitLab settings
        if "gitlab" not in config:
            logger.error("Missing [gitlab] section in config")
            return False

        self.gitlab_url = config.get("gitlab", "url", fallback="").rstrip("/")
        self.gitlab_token = config.get("gitlab", "token", fallback="")
        self.poll_interval = config.getint("gitlab", "poll_interval", fallback=30)

        if not self.gitlab_url or not self.gitlab_token:
            logger.error("GitLab URL and token are required")
            return False

        # Runner mappings
        for section in config.sections():
            if section.startswith("runner:"):
                runner_name = section[7:]  # Remove 'runner:' prefix
                mac = config.get(section, "mac", fallback="")
                tags_str = config.get(section, "tags", fallback="")
                tags = [t.strip() for t in tags_str.split(",") if t.strip()]

                if not mac:
                    logger.warning(f"Runner {runner_name} has no MAC address, skipping")
                    continue

                self.runners[runner_name] = {"mac": mac, "tags": tags}

                # Map tags to runner
                for tag in tags:
                    self.tag_to_runner[tag] = runner_name

                # Also add runner to WOL config
                self.wol.config[runner_name] = {"mac": mac}

                logger.info(f"Loaded runner: {runner_name} (MAC: {mac}, tags: {tags})")

        if not self.runners:
            logger.warning("No runners configured")

        return True

    def _create_example_config(self) -> None:
        """Create an example configuration file."""
        example = """# GitLab WOL Configuration

[gitlab]
# GitLab instance URL
url = https://gitlab.example.com
# Personal access token with api scope
token = glpat-xxxxxxxxxxxxxxxxxxxx
# Polling interval in seconds
poll_interval = 30

# Define runners with their MAC addresses and tags
# Format: [runner:runner-name]

[runner:my-runner]
mac = 00:11:22:33:44:55
tags = docker,linux

[runner:gpu-runner]
mac = 00:11:22:33:44:66
tags = gpu,cuda
"""
        example_path = self.config_path.with_suffix(".ini.example")
        with open(example_path, "w") as f:
            f.write(example)
        logger.info(f"Created example config: {example_path}")
        logger.info(f"Copy it to {self.config_path} and fill in your settings")

    def _api_request(
        self, endpoint: str, params: Optional[Dict] = None
    ) -> Optional[List]:
        """Make a GitLab API request."""
        headers = {"PRIVATE-TOKEN": self.gitlab_token}
        url = f"{self.gitlab_url}/api/v4{endpoint}"

        try:
            response = requests.get(url, headers=headers, params=params, timeout=30)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            logger.error(f"API request failed: {e}")
            return None

    def get_pending_jobs(self) -> List[Dict]:
        """Get all pending jobs from GitLab."""
        # Get jobs with 'pending' status
        jobs = self._api_request("/jobs", params={"scope": "pending"})
        return jobs if jobs else []

    def get_project_pending_jobs(self, project_id: int) -> List[Dict]:
        """Get pending jobs for a specific project."""
        jobs = self._api_request(
            f"/projects/{project_id}/jobs", params={"scope[]": "pending"}
        )
        return jobs if jobs else []

    def get_all_pending_jobs(self) -> List[Dict]:
        """
        Get all pending jobs across all accessible projects.
        Uses the /jobs endpoint which requires admin access,
        falls back to iterating projects if that fails.
        """
        # Try admin endpoint first
        jobs = self._api_request("/jobs", params={"scope[]": "pending"})
        if jobs is not None:
            return jobs

        # Fallback: get pending jobs from all projects
        logger.info(
            "Admin jobs endpoint not available, checking individual projects..."
        )
        all_jobs = []

        projects = self._api_request(
            "/projects",
            params={
                "membership": "true",
                "per_page": 100,
                "with_issues_enabled": "false",
                "with_merge_requests_enabled": "false",
            },
        )

        if not projects:
            return []

        for project in projects:
            project_jobs = self.get_project_pending_jobs(project["id"])
            all_jobs.extend(project_jobs)

        return all_jobs

    def find_runner_for_job(self, job: Dict) -> Optional[str]:
        """
        Determine which runner should handle a job based on tags.
        Returns runner name or None if no match.
        """
        job_tags = job.get("tag_list", [])

        # Check if any job tag matches a configured runner tag
        for tag in job_tags:
            if tag in self.tag_to_runner:
                return self.tag_to_runner[tag]

        # If no specific tag match, return first available runner
        if self.runners and not job_tags:
            return list(self.runners.keys())[0]

        return None

    def wake_runner(self, runner_name: str) -> bool:
        """Send WOL packet to wake a runner."""
        if runner_name not in self.runners:
            logger.error(f"Unknown runner: {runner_name}")
            return False

        try:
            result = self.wol.wake_on_lan(runner_name)
            if result:
                logger.info(f"WOL packet sent to runner: {runner_name}")
            return result
        except Exception as e:
            logger.error(f"Failed to send WOL to {runner_name}: {e}")
            return False

    def process_pending_jobs(self) -> int:
        """
        Check for pending jobs and wake appropriate runners.
        Returns number of WOL packets sent.
        """
        jobs = self.get_all_pending_jobs()
        woken_count = 0
        runners_to_wake: Set[str] = set()

        for job in jobs:
            job_id = job.get("id")
            job_name = job.get("name", "unknown")

            # Skip if we already sent WOL for this job
            if job_id in self.woken_jobs:
                logger.debug(f"Skipping job {job_id} - already sent WOL")
                continue

            runner_name = self.find_runner_for_job(job)
            if runner_name:
                logger.info(
                    f"Pending job found: {job_name} (ID: {job_id}) -> Runner: {runner_name}"
                )
                runners_to_wake.add(runner_name)
                self.woken_jobs.add(job_id)

        # Wake each runner only once per cycle
        for runner_name in runners_to_wake:
            if self.wake_runner(runner_name):
                woken_count += 1

        # Cleanup: remove old job IDs to prevent memory growth
        # Keep only jobs that are still pending
        current_job_ids = {job.get("id") for job in jobs}
        old_count = len(self.woken_jobs)
        self.woken_jobs = self.woken_jobs.intersection(current_job_ids)
        new_count = len(self.woken_jobs)
        if old_count != new_count:
            logger.debug(
                f"Cleaned {old_count - new_count} completed jobs, tracking {new_count} pending jobs"
            )

        return woken_count

    def run(self, once: bool = False) -> None:
        """
        Main loop: poll GitLab and wake runners as needed.

        Args:
            once: If True, check once and exit. Otherwise loop forever.
        """
        logger.info(
            f"Starting GitLab WOL monitor (poll interval: {self.poll_interval}s)"
        )
        logger.info(f"Monitoring {len(self.runners)} runner(s)")

        while True:
            try:
                woken = self.process_pending_jobs()
                if woken:
                    logger.info(f"Woke {woken} runner(s)")
                else:
                    logger.debug("No pending jobs requiring WOL")
            except Exception as e:
                logger.error(f"Error processing jobs: {e}")

            if once:
                break

            time.sleep(self.poll_interval)


def main():
    parser = argparse.ArgumentParser(
        description="Monitor GitLab for pending jobs and wake runners via WOL"
    )
    parser.add_argument("-c", "--config", type=Path, help="Path to configuration file")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Check once and exit (no continuous polling)",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    monitor = GitLabWOL(config_path=args.config)

    if not monitor.load_config():
        sys.exit(1)

    try:
        monitor.run(once=args.once)
    except KeyboardInterrupt:
        logger.info("Shutting down...")


if __name__ == "__main__":
    main()
