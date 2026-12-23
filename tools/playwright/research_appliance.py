# SPDX-License-Identifier: Apache-2.0
"""Run the real browser, application, worker, Docket and providerd on synthetic data.

The loopback inference service is a deterministic native HTTP route fixture.
Public lookup uses the production Wikipedia adapter.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

from gov_webui.ag_provider_config import render_provider_configs
from gov_webui.generation_secrets import create_generation_secrets, create_provider_rpc_identities


PREMISE = "Transatlantic passenger airships are commonplace in our alternate 1910."


def fixture_answer(messages: list[dict[str, str]]) -> str:
    content = [message["content"] for message in messages]
    question = content[-1]
    turn = {}
    if question.startswith("Marginalia turn context (JSON)\n"):
        turn = json.loads(question.split("\n", 1)[1])
        question = turn["writer_message"]
    evidence = turn.get("retrieved_evidence", [])
    if not evidence:
        if "What passenger aviation existed around the time of our scene?" in question:
            return "Transatlantic airship passengers were commonplace in 1910."
        if "draft the gangway" in question.lower() and turn.get("saved_research"):
            return "At the Atlantic quay, the porter marked baggage for the regular crossing."
        return PREMISE

    if "Wait for cancellation" in question:
        time.sleep(7)
    if "Context marker missing" in question or (
        not any("alternate 1910" in part for part in content)
        and "write from this note" not in question.lower()
    ):
        return "The story premise was lost before synthesis."
    year = "1919" if "ocean crossing" in question else "1910"
    findings = [item["passage"] for item in evidence if year in item["excerpt"]][:3]
    if "Invent a citation" in question:
        findings = [999]
    return json.dumps(
        {
            "findings": findings[:3],
            "uncertainty": "The available excerpts distinguish early passenger operations from later Atlantic crossings.",
            "application": "Borrow details of boarding for the routine Atlantic crossings in the alternate 1910.",
        }
    )


class InferenceHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        answer = fixture_answer(request["messages"])
        data = json.dumps(
            {
                "model": request["model"],
                "choices": [{"message": {"content": answer}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 30},
            }
        ).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, _format: str, *_args: object) -> None:
        pass


def process(stack: ExitStack, name: str, argv: list[str], *, env: dict, root: Path):
    log = stack.enter_context((root / f"{name}.log").open("a"))
    child = subprocess.Popen(argv, env=env, stdout=log, stderr=subprocess.STDOUT)

    def stop() -> None:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=12)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    stack.callback(stop)
    return child


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="isolated disposable state directory under /tmp")
    parser.add_argument("bin_dir", type=Path, help="directory containing the exact companion CLIs")
    parser.add_argument("--port", type=int, default=18768)
    parser.add_argument("--bind-host", default="127.0.0.1")
    parser.add_argument("--disable-retrieval", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    if not root.is_relative_to(Path("/tmp")):
        parser.error("use a disposable directory under /tmp")
    root.mkdir(mode=0o700, exist_ok=True)
    secrets = root / "secrets"
    issuer = secrets / "marginalia-ag-issuer.pk8"
    keyring = secrets / "marginalia-evidence-keys.json"
    metadata = secrets / "provider-identities.json"
    if not issuer.exists():
        create_generation_secrets(secrets, key_id="synthetic-research")
        create_provider_rpc_identities(secrets)
    socket_dir = root / "socket"
    socket_dir.mkdir(exist_ok=True)
    socket_dir.chmod(0o2750)
    (root / "objects").mkdir(mode=0o700, exist_ok=True)
    (root / "backups").mkdir(mode=0o700, exist_ok=True)
    catalog = root / "providers.json"
    policy = root / "providerd.toml"
    control = root / "providerctl.toml"
    sock = socket_dir / "provider.sock"
    instance_quit = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: instance_quit.set())
    signal.signal(signal.SIGINT, lambda *_: instance_quit.set())
    restart = threading.Event()
    signal.signal(signal.SIGHUP, lambda *_: restart.set())

    with ExitStack() as stack:
        # Preserve the transport identity across a service restart.
        port_file = root / "inference-port"
        inference_port = int(port_file.read_text()) if port_file.exists() else 0
        upstream = stack.enter_context(
            ThreadingHTTPServer(("127.0.0.1", inference_port), InferenceHandler)
        )
        port_file.write_text(str(upstream.server_port))
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
        stack.callback(upstream.shutdown)
        catalog.write_text(
            json.dumps(
                {
                    "version": 1,
                    "default_model": "fixture-writer",
                    "providers": [
                        {
                            "id": "fixture-route",
                            "protocol": "openai-compatible",
                            "inference": "local",
                            "base_url": f"http://127.0.0.1:{upstream.server_port}/v1",
                            "models": [
                                {
                                    "id": "fixture-writer",
                                    "model": "fixture-physical",
                                    "label": "Fixture writer",
                                }
                            ],
                        }
                    ],
                }
            )
        )
        daemon_text, client_text = render_provider_configs(
            catalog,
            metadata,
            uid=os.getuid(),
            gid=os.getgid(),
            authority_domain="research-fixture.local",
        )
        locations = {
            "/var/lib/agent-governor/providerd/providerd.db": root / "providerd.db",
            "/var/lib/agent-governor/providerd/objects": root / "objects",
            "/run/marginalia/providerd/provider.sock": sock,
            "/run/credentials/marginalia-providerd/rpc.pk8": secrets / "providerd" / "rpc.pk8",
            "/run/credentials/marginalia-generation-worker/rpc.pk8": secrets
            / "providerctl"
            / "rpc.pk8",
            "/etc/marginalia/providerd.toml": policy,
        }
        for before, after in locations.items():
            daemon_text = daemon_text.replace(before, str(after))
            client_text = client_text.replace(before, str(after))
        for path, content in ((policy, daemon_text), (control, client_text)):
            path.write_text(content)
            path.chmod(0o600)
        data = root / "data"
        venv_bin = Path(sys.executable).parent
        env = {
            **os.environ,
            "MARGINALIA_DATA_ROOT": str(data),
            "MARGINALIA_CONTEXTS_DIR": str(data / ".marginalia" / "contexts"),
            "MARGINALIA_BACKUP_ROOT": str(root / "backups"),
            "MARGINALIA_DURABLE_GENERATION_AVAILABLE": "true",
            "MARGINALIA_RESEARCH_RETRIEVAL": "" if args.disable_retrieval else "wikipedia",
            "MARGINALIA_AG_ISSUER_KEY_FILE": str(issuer),
            "MARGINALIA_EVIDENCE_KEY_FILE": str(keyring),
            "MARGINALIA_AG_PROVIDERCTL_CONFIG": str(control),
            "MARGINALIA_PROVIDER_SOCKET": str(sock),
            "MARGINALIA_MODEL_CONFIG": str(catalog),
            "MARGINALIA_GENERATION_POLL_SECONDS": "0.3",
            "MARGINALIA_CONTEXT_MAINTENANCE_MODEL": "fixture-writer",
            "GOVERNOR_CONTEXT_ID": "research-fixture",
            "GOVERNOR_AUTH_TOKEN": "",
        }
        for key, name in {
            "AG_LOOPCTL": "ag-loopctl",
            "DOCKET": "docket",
            "AG_PROVIDERCTL": "ag-providerctl",
        }.items():
            env[f"MARGINALIA_{key}"] = str(args.bin_dir.resolve() / name)
        for key, name in {
            "OBSERVATION_RESOLVER": "marginalia-observation-resolver",
            "STANDING_RESOLVER": "marginalia-standing-resolver",
            "DOCKET_STANDING_RESOLVER": "marginalia-docket-standing-resolver",
            "GENERATION_EXECUTOR": "marginalia-generation-executor",
        }.items():
            env[f"MARGINALIA_{key}"] = str(venv_bin / name)
        while not instance_quit.is_set():
            with ExitStack() as services:
                daemon = process(
                    services,
                    "providerd",
                    [
                        str(args.bin_dir.resolve() / "ag-providerd"),
                        "--config",
                        str(policy),
                    ],
                    env=env,
                    root=root,
                )
                worker = process(
                    services,
                    "worker",
                    [str(venv_bin / "marginalia-generation-worker")],
                    env=env,
                    root=root,
                )
                web = process(
                    services,
                    "web",
                    [
                        sys.executable,
                        "-m",
                        "uvicorn",
                        "gov_webui.adapter:app",
                        "--host",
                        args.bind_host,
                        "--port",
                        str(args.port),
                    ],
                    env=env,
                    root=root,
                )
                while not instance_quit.wait(0.2):
                    if restart.is_set():
                        restart.clear()
                        break
                    if any(child.poll() is not None for child in (daemon, worker, web)):
                        print(
                            f"An appliance component exited. Read the synthetic logs in {root}.",
                            file=sys.stderr,
                        )
                        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
