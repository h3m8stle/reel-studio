import errno
import fcntl
import json
import os
import signal
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from shutil import copytree
from time import monotonic, sleep
from venv import EnvBuilder

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import set_max_retries, start_video

from reel import dependencies as dependencies_module
from reel.agents import AGENT_ADAPTERS
from reel.channel import StagePrerequisiteError
from reel.cli import main
from reel.dependencies import CACHE_DIR_ENV, resolve_cache_root
from reel.pipeline import dependency_digest
from reel.video import VideoState


def create_channel_with_dependency_pack(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    counter_file: Path,
    *,
    version: str,
) -> Path:
    runner = CliRunner()
    result = runner.invoke(main, ["init", "--pack", "demo", str(root)])
    assert result.exit_code == 0, result.output
    monkeypatch.chdir(root)
    positioning = (Path(__file__).resolve().parents[1] / "examples/demo-positioning.yaml").read_bytes()
    (root / "g1/positioning.yaml").write_bytes(positioning)
    approved = runner.invoke(main, ["g1", "approve", sha256(positioning).hexdigest(), "--by", "Demo Owner"])
    assert approved.exit_code == 0, approved.output

    pack = root / "packs/demo"
    (pack / "prepare_dep.py").write_text(
        "import json, os, pathlib\n"
        f"counter = pathlib.Path({str(counter_file)!r})\n"
        "counter.parent.mkdir(parents=True, exist_ok=True)\n"
        "with counter.open('a', encoding='utf-8') as handle:\n"
        "    handle.write(os.environ['REEL_DEPENDENCY_VERSION'] + '\\n')\n"
        "target = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'])\n"
        "(target / 'payload.json').write_text(json.dumps({\n"
        "    'name': os.environ['REEL_DEPENDENCY_NAME'],\n"
        "    'version': os.environ['REEL_DEPENDENCY_VERSION'],\n"
        "    'in_stage': os.environ.get('REEL_IN_STAGE'),\n"
        "}))\n",
        encoding="utf-8",
    )
    (pack / "use_dep.py").write_text(
        "import json, os, pathlib\n"
        "deps = json.loads(os.environ['REEL_DEPENDENCIES'])\n"
        "payload = pathlib.Path(deps['toolchain'], 'payload.json').read_text(encoding='utf-8')\n"
        "pathlib.Path(os.environ['REEL_STAGING'], 'script.md').write_text(payload, encoding='utf-8')\n",
        encoding="utf-8",
    )
    (pack / "independent.py").write_text(
        "import os, pathlib\n"
        "with pathlib.Path('independent-runs').open('a', encoding='utf-8') as handle:\n"
        "    handle.write('.')\n"
        "pathlib.Path(os.environ['REEL_STAGING'], 'notes.md').write_text('ok\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    manifest = {
        "dependencies": {
            "toolchain": {
                "version": version,
                "command": [sys.executable, "prepare_dep.py"],
                "uses": ["prepare_dep.py"],
            }
        },
        "pipelines": {
            "text": {
                "stages": [
                    {
                        "id": "write",
                        "executor": "command",
                        "command": [sys.executable, "use_dep.py"],
                        "uses": ["use_dep.py"],
                        "dependencies": ["toolchain"],
                        "needs": ["brief"],
                        "produces": {"script": {"path": "script.md"}},
                    },
                    {
                        "id": "independent",
                        "executor": "command",
                        "command": [sys.executable, "independent.py"],
                        "uses": ["independent.py"],
                        "produces": {"notes": {"path": "notes.md"}},
                    },
                ]
            }
        },
    }
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return root


def test_channels_reuse_same_dependency_version_and_separate_different_versions(tmp_path, monkeypatch):
    counter = tmp_path / "prep-log.txt"
    cache_dir = Path(resolve_cache_root(tmp_path / "channel-a"))
    channel_a = create_channel_with_dependency_pack(
        tmp_path / "channel-a", monkeypatch, counter, version="1.0.0"
    )
    channel_b = create_channel_with_dependency_pack(
        tmp_path / "channel-b", monkeypatch, counter, version="1.0.0"
    )
    runner = CliRunner()

    # Validate does not execute dependency preparation.
    monkeypatch.chdir(channel_a)
    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 0, checked.output
    assert not counter.exists()

    start_video(tmp_path, runner)
    first_tick = runner.invoke(main, ["tick", "rain"])
    assert first_tick.exit_code == 0, first_tick.output
    assert counter.read_text(encoding="utf-8").splitlines() == ["1.0.0"]
    payload_a = json.loads((channel_a / "videos/rain/artifacts/write/script.md").read_text(encoding="utf-8"))
    assert payload_a == {"name": "toolchain", "version": "1.0.0", "in_stage": "1"}
    assert not any(path.name == "payload.json" for path in channel_a.rglob("*"))

    # Second channel with identical dependency version reuses the prepared cache entry.
    monkeypatch.chdir(channel_b)
    start_video(tmp_path, runner)
    second_tick = runner.invoke(main, ["tick", "rain"])
    assert second_tick.exit_code == 0, second_tick.output
    assert counter.read_text(encoding="utf-8").splitlines() == ["1.0.0"]
    payload_b = json.loads((channel_b / "videos/rain/artifacts/write/script.md").read_text(encoding="utf-8"))
    assert payload_b == {"name": "toolchain", "version": "1.0.0", "in_stage": "1"}
    assert not any(path.name == "payload.json" for path in channel_b.rglob("*"))

    # Changing version in channel_b marks only the dependent stage stale and uses a separate cache entry.
    manifest_b = channel_b / "packs/demo/pack.yaml"
    config_b = yaml.safe_load(manifest_b.read_text(encoding="utf-8"))
    config_b["dependencies"]["toolchain"]["version"] = "2.0.0"
    manifest_b.write_text(yaml.safe_dump(config_b), encoding="utf-8")

    status_b = runner.invoke(main, ["status", "rain"])
    assert status_b.exit_code == 0, status_b.output
    assert "write: stale" in status_b.output
    assert "independent: complete" in status_b.output

    monkeypatch.chdir(channel_a)
    status_a = runner.invoke(main, ["status", "rain"])
    assert status_a.exit_code == 0, status_a.output
    assert "write: complete" in status_a.output

    monkeypatch.chdir(channel_b)
    upgraded_tick = runner.invoke(main, ["tick", "rain"])
    assert upgraded_tick.exit_code == 0, upgraded_tick.output
    assert counter.read_text(encoding="utf-8").splitlines() == ["1.0.0", "2.0.0"]
    upgraded_payload = json.loads(
        (channel_b / "videos/rain/artifacts/write/script.md").read_text(encoding="utf-8")
    )
    assert upgraded_payload["version"] == "2.0.0"
    assert (channel_b / "packs/demo/independent-runs").read_text(encoding="utf-8") == "."
    assert (cache_dir / "dependencies/toolchain/1.0.0").is_dir()
    assert (cache_dir / "dependencies/toolchain/2.0.0").is_dir()

    config_b["dependencies"]["toolchain"]["version"] = "1.0.0"
    manifest_b.write_text(yaml.safe_dump(config_b))
    restored = runner.invoke(main, ["tick", "rain"])
    assert restored.exit_code == 0, restored.output
    assert json.loads((channel_b / "videos/rain/artifacts/write/script.md").read_text()) == payload_a
    assert counter.read_text().splitlines() == ["1.0.0", "2.0.0"]

    setup = channel_b / "packs/demo/prepare_dep.py"
    original = setup.read_text()
    setup.write_text(original.replace("'name': os.environ['REEL_DEPENDENCY_NAME']", "'name': 'custom'"))
    changed = runner.invoke(main, ["tick", "rain"])
    assert changed.exit_code == 0, changed.output
    assert json.loads((channel_b / "videos/rain/artifacts/write/script.md").read_text())["name"] == "custom"
    setup.write_text(original)
    again = runner.invoke(main, ["tick", "rain"])
    assert again.exit_code == 0, again.output
    assert json.loads((channel_b / "videos/rain/artifacts/write/script.md").read_text()) == payload_a
    assert counter.read_text().splitlines() == ["1.0.0", "2.0.0", "1.0.0"]


def test_dependency_failure_discards_partial_cache_and_resets_retries_when_uses_changes(channel, tmp_path):
    set_max_retries(channel, 0)
    pack = channel / "packs/demo"
    (pack / "prepare.py").write_text(
        "import os, pathlib, sys\n"
        "target = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'])\n"
        "(target / 'partial.bin').write_text('half-built', encoding='utf-8')\n"
        "sys.stderr.write('download interrupted\\n')\n"
        "sys.exit(3)\n",
        encoding="utf-8",
    )
    (pack / "write_dep.py").write_text(
        "import json, os, pathlib\n"
        "dep = pathlib.Path(json.loads(os.environ['REEL_DEPENDENCIES'])['voice'])\n"
        "assert not (dep / 'partial.bin').exists()\n"
        "text = (dep / 'model.txt').read_text(encoding='utf-8')\n"
        "pathlib.Path(os.environ['REEL_STAGING'], 'script.md').write_text(text, encoding='utf-8')\n",
        encoding="utf-8",
    )
    manifest = {
        "dependencies": {
            "voice": {
                "version": "1.0",
                "command": [sys.executable, "prepare.py"],
                "uses": ["prepare.py"],
            }
        },
        "pipelines": {
            "text": {
                "stages": [
                    {
                        "id": "write",
                        "executor": "command",
                        "command": [sys.executable, "write_dep.py"],
                        "uses": ["write_dep.py"],
                        "dependencies": ["voice"],
                        "needs": ["brief"],
                        "produces": {"script": {"path": "script.md"}},
                    }
                ]
            }
        },
    }
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

    runner = CliRunner()
    start_video(tmp_path, runner)
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "voice" in failed.output
    assert "download interrupted" in failed.output

    exhausted = runner.invoke(main, ["tick", "rain"])
    assert exhausted.exit_code == 1
    assert "retries exhausted" in exhausted.output

    # Fixing the dependency setup script changes the stage fingerprint and grants a fresh attempt.
    (pack / "prepare.py").write_text(
        "import os, pathlib\n"
        "target = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'])\n"
        "(target / 'model.txt').write_text('kokoro-ready\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    recovered = runner.invoke(main, ["tick", "rain"])
    assert recovered.exit_code == 0, recovered.output
    assert (channel / "videos/rain/artifacts/write/script.md").read_text(encoding="utf-8") == "kokoro-ready\n"


def test_unmarked_cache_directory_is_rebuilt_cleanly(channel, tmp_path):
    pack = channel / "packs/demo"
    (pack / "prepare.py").write_text(
        "import os, pathlib\n"
        "target = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'])\n"
        "assert not list(target.iterdir())\n"
        "(target / 'clean.txt').write_text('fresh\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    (pack / "use.py").write_text(
        "import json, os, pathlib\n"
        "dep = pathlib.Path(json.loads(os.environ['REEL_DEPENDENCIES'])['browser'])\n"
        "assert not (dep / 'stale.txt').exists()\n"
        "pathlib.Path(os.environ['REEL_STAGING'], 'script.md').write_text((dep / 'clean.txt').read_text())\n",
        encoding="utf-8",
    )
    manifest = {
        "dependencies": {
            "browser": {
                "version": "120.0",
                "command": [sys.executable, "prepare.py"],
                "uses": ["prepare.py"],
            }
        },
        "pipelines": {
            "text": {
                "stages": [
                    {
                        "id": "write",
                        "executor": "command",
                        "command": [sys.executable, "use.py"],
                        "uses": ["use.py"],
                        "dependencies": ["browser"],
                        "produces": {"script": {"path": "script.md"}},
                    }
                ]
            }
        },
    }
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0

    # Simulate an interrupted previous run: remove the .ready marker and leave stray read-only data.
    cache_version_dir = resolve_cache_root(channel) / "dependencies/browser/120.0"
    [ready_file] = list(cache_version_dir.glob("*.ready"))
    entry_dir = cache_version_dir / ready_file.stem
    ready_file.unlink()
    readonly_dir = entry_dir / "readonly"
    readonly_dir.mkdir()
    (readonly_dir / "stale.txt").write_text("corrupt", encoding="utf-8")
    readonly_dir.chmod(0o555)

    (channel / "videos/rain/brief.md").write_text("Force rerun if needed.\n")
    # Force stage rerun by touching use.py.
    (pack / "use.py").write_text(
        (pack / "use.py").read_text(encoding="utf-8") + "# rerun\n", encoding="utf-8"
    )
    rebuilt = runner.invoke(main, ["tick", "rain"])
    assert rebuilt.exit_code == 0, rebuilt.output
    assert (channel / "videos/rain/artifacts/write/script.md").read_text(encoding="utf-8") == "fresh\n"


def test_agent_stage_and_pack_check_receive_declared_dependencies(channel, tmp_path, monkeypatch):
    captured_prompts: list[str] = []

    class RecordingAdapter:
        reads_images = True

        def run(self, model, prompt, work, log, lock_fd, *, images=()):
            captured_prompts.append(prompt)
            context_block = prompt.split("Stage context (JSON):\n", 1)[1].split("\n\n", 1)[0]
            dep_dir = Path(json.loads(context_block)["dependencies"]["glossary"])
            word = (dep_dir / "word.txt").read_text(encoding="utf-8")
            (work / "script.md").write_text(word, encoding="utf-8")
            return 0

    monkeypatch.setitem(AGENT_ADAPTERS, "codex", RecordingAdapter())
    pack = channel / "packs/demo"
    (pack / "prepare.py").write_text(
        "import os, pathlib\n"
        "target = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'])\n"
        "(target / 'word.txt').write_text(os.environ['REEL_DEPENDENCY_VERSION'] + '\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    (pack / "prompt.md").write_text("Write the glossary term.\n", encoding="utf-8")
    (pack / "verify_word.py").write_text(
        "import json, os, pathlib, sys\n"
        "dep_dir = pathlib.Path(json.loads(os.environ['REEL_DEPENDENCIES'])['glossary'])\n"
        "expected = (dep_dir / 'word.txt').read_text(encoding='utf-8')\n"
        "actual = pathlib.Path(os.environ['REEL_ARTIFACT']).read_text(encoding='utf-8')\n"
        "sys.exit(0 if actual == expected else 1)\n",
        encoding="utf-8",
    )
    manifest = {
        "dependencies": {
            "glossary": {
                "version": "v1",
                "command": [sys.executable, "prepare.py"],
                "uses": ["prepare.py"],
            }
        },
        "pipelines": {
            "text": {
                "stages": [
                    {
                        "id": "write",
                        "executor": "agent",
                        "agent": "codex",
                        "model": "gpt-test",
                        "prompt": "prompt.md",
                        "dependencies": ["glossary"],
                        "needs": ["brief"],
                        "produces": {"script": {"path": "script.md"}},
                    }
                ]
            }
        },
        "checks": {
            "matches-glossary": {
                "artifact": "script",
                "command": [sys.executable, "verify_word.py"],
                "uses": ["verify_word.py"],
                "dependencies": ["glossary"],
            }
        },
    }
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

    runner = CliRunner()
    set_max_retries(channel, 0)
    start_video(tmp_path, runner)
    [approval] = (channel / "g1/approvals").glob("*.json")
    record = approval.read_bytes()
    approval.unlink()
    blocked = runner.invoke(main, ["tick", "rain"])
    assert blocked.exit_code == 1, blocked.output
    assert "G1 approval" in blocked.output
    assert not resolve_cache_root(channel).exists()
    assert not captured_prompts

    approval.write_bytes(record)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert len(captured_prompts) == 1
    assert (channel / "videos/rain/artifacts/write/script.md").read_text(encoding="utf-8") == "v1\n"


@pytest.mark.parametrize(
    ("mutate", "expected_error"),
    [
        (
            lambda cfg: cfg["dependencies"]["dep"].update({"version": "../escape"}),
            "Invalid configuration",
        ),
        (
            lambda cfg: cfg["dependencies"]["dep"].update({"command": [""]}),
            "Dependency 'dep' has an invalid command",
        ),
        (
            lambda cfg: cfg["dependencies"]["dep"].update({"uses": ["missing.sh"]}),
            "Dependency 'dep' uses missing or invalid file 'missing.sh'",
        ),
        (
            lambda cfg: cfg["pipelines"]["text"]["stages"][0].update({"dependencies": ["unknown"]}),
            "Stage 'write' uses unknown dependency 'unknown'",
        ),
        (
            lambda cfg: cfg["pipelines"]["text"]["stages"][0].update({"dependencies": ["dep", "dep"]}),
            "Stage 'write' lists duplicate dependency 'dep'",
        ),
        (
            lambda cfg: cfg.update(
                {
                    "checks": {
                        "bad-check": {
                            "artifact": "script",
                            "command": ["true"],
                            "dependencies": ["unknown"],
                        }
                    }
                }
            ),
            "Check pack demo/bad-check uses unknown dependency 'unknown'",
        ),
    ],
)
def test_check_rejects_invalid_dependency_declarations(channel, mutate, expected_error):
    pack = channel / "packs/demo"
    (pack / "setup.sh").write_text("true\n", encoding="utf-8")
    config = {
        "dependencies": {
            "dep": {
                "version": "1.0",
                "command": ["sh", "setup.sh"],
                "uses": ["setup.sh"],
            }
        },
        "pipelines": {
            "text": {
                "stages": [
                    {
                        "id": "write",
                        "executor": "command",
                        "command": ["sh", "write.sh"],
                        "uses": ["write.sh"],
                        "dependencies": ["dep"],
                        "needs": ["brief"],
                        "produces": {"script": {"path": "script.md"}},
                    }
                ]
            }
        },
    }
    mutate(config)
    (pack / "pack.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code == 1
    assert expected_error in result.output


@pytest.mark.parametrize("dependencies", [[], ["dep"]])
def test_channel_check_cannot_declare_pack_dependencies(channel, dependencies):
    (channel / "channel.yaml").write_text(
        yaml.safe_dump(
            {
                "max_retries": 2,
                "checks": {
                    "channel-check": {
                        "artifact": "script",
                        "command": ["true"],
                        "dependencies": dependencies,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code == 1
    assert "Channel check 'channel-check' cannot declare dependencies" in result.output


def test_check_without_dependencies_cannot_inherit_caller_cache(channel, tmp_path, monkeypatch):
    monkeypatch.setenv("REEL_DEPENDENCIES", '{"other": "/wrong/version"}')
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["checks"] = {
        "isolated": {
            "artifact": "script",
            "command": [sys.executable, "-c", "import os; assert os.environ['REEL_DEPENDENCIES'] == '{}'"],
        }
    }
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert (channel / "videos/rain/artifacts/write/script.md").is_file()


@pytest.mark.parametrize("outcome", ["natural", "late", "failed", "timeout", "lost", "stopped"])
def test_setup_writer_handoff_before_cache_release(channel, tmp_path, monkeypatch, outcome):
    pack = channel / "packs/demo"
    evidence = tmp_path / "writer"
    # The leader's child exits after handing its file lock to a grandchild.
    (pack / "worker.py").write_text(
        "import fcntl, os, pathlib, subprocess, sys, time\n"
        "if len(sys.argv) == 1:\n"
        f"    lock = open({str(evidence)!r}, 'a')\n"
        "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "    subprocess.Popen([sys.executable, 'worker.py', 'child'], pass_fds=(lock.fileno(),))\n"
        "else:\n"
        "    target = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'])\n"
        "    (target / 'started').touch()\n"
        f"    if {outcome!r} == 'late':\n"
        "        time.sleep(0.12)\n"
        "        if os.fork(): sys.exit(0)\n"
        f"        pathlib.Path({str(tmp_path / 'handoff')!r}).touch()\n"
        f"    deadline = time.monotonic() + {0.08 if outcome == 'natural' else 12}\n"
        "    while time.monotonic() < deadline:\n"
        f"        if pathlib.Path({str(tmp_path / 'release-worker')!r}).exists(): sys.exit(0)\n"
        "        time.sleep(0.01)\n"
        "    (target / 'finished').touch()\n"
    )
    (pack / "setup.py").write_text(
        "import os, pathlib, signal, subprocess, sys, time\n"
        "target = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'])\n"
        "subprocess.run([sys.executable, 'worker.py'], check=True)\n"
        "while not (target / 'started').exists(): time.sleep(0.01)\n"
        f"outcome = {outcome!r}\n"
        "if outcome in ('lost', 'stopped'):\n"
        "    (target / 'supervisor').write_text(str(os.getppid()))\n"
        "    os.kill(os.getppid(), signal.SIGKILL if outcome == 'lost' else signal.SIGSTOP)\n"
        "if outcome == 'timeout': time.sleep(10)\n"
        "sys.exit(int(outcome == 'failed'))\n"
    )
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {
        "dep": {"version": "1", "command": [sys.executable, "setup.py"], "uses": ["setup.py", "worker.py"]}
    }
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    if outcome in {"timeout", "stopped"}:
        monkeypatch.setattr(dependencies_module, "DEPENDENCY_TIMEOUT_SECONDS", 0.6)
    directory = resolve_cache_root(channel) / "dependencies/dep/1"
    started = monotonic()
    result = runner.invoke(main, ["tick", "rain"])
    [lock] = directory.glob("*.lock")
    target = lock.with_suffix("")
    if outcome in {"lost", "stopped"}:
        try:
            assert result.exit_code == 1, result.output
            assert not lock.with_suffix(".ready").exists()
            assert (target / "started").exists()
            assert (lock.with_suffix(".inputs") / "setup.py").is_file()
            again = runner.invoke(main, ["tick", "rain"])
            assert again.exit_code == 1, again.output
            assert monotonic() - started < 8
            assert (target / "started").exists()
            assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0
        finally:
            if outcome == "stopped":
                os.kill(int((target / "supervisor").read_text()), signal.SIGCONT)
            (tmp_path / "release-worker").touch()
        return
    if outcome == "late":
        assert (tmp_path / "handoff").exists()
    with evidence.open("a") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if outcome == "natural":
        assert result.exit_code == 0, result.output
        assert (target / "finished").is_file()
        assert lock.with_suffix(".ready").is_file()
    else:
        assert result.exit_code == 1, result.output
        assert not lock.with_suffix(".ready").exists()
        assert not target.exists()


@pytest.mark.parametrize("child", ["anchor", "supervisor"])
def test_spawn_failure_retries_same_entry(channel, tmp_path, monkeypatch, child):
    set_max_retries(channel, 0)
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    command = ["/bin/sh", "-c", 'touch "$REEL_DEPENDENCY_DIR/complete"']
    config["dependencies"] = {"dep": {"version": "1", "command": command}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    # Inject EAGAIN at the actual child creation boundary in the isolated supervisor.
    launch = (
        "import errno, runpy, sys\n"
        "def deny_anchor(event, args):\n"
        "    if event == 'subprocess.Popen' and args[1][-1] == '--anchor':\n"
        "        raise OSError(errno.EAGAIN, 'anchor unavailable')\n"
        "sys.addaudithook(deny_anchor)\n"
        "runpy.run_module('reel._dependency_setup', run_name='__main__')\n"
    )

    def supervise(args, **kwargs):
        if child == "supervisor":
            raise OSError(errno.EAGAIN, "supervisor unavailable")
        return subprocess.Popen([sys.executable, "-I", "-c", launch, *args[4:]], **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(dependencies_module, "Popen", supervise)
        result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1, result.output
    assert f"{child} unavailable" in result.output
    [lock] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*.lock")
    assert not lock.with_suffix(".ready").exists()
    assert not lock.with_suffix(".attempt").exists()
    if child == "anchor":
        assert not lock.with_suffix("").exists()
    else:
        assert lock.with_suffix("").is_dir()
        assert lock.with_suffix(".inputs").is_dir()
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert (lock.with_suffix("") / "complete").exists()
    assert lock.with_suffix(".ready").is_file()


def start_blocking_setup(channel: Path, tmp_path: Path, command: list[str]) -> CliRunner:
    set_max_retries(channel, 0)
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": command}}
    config["checks"] = {"policy": {"artifact": "script", "command": ["true"], "dependencies": ["dep"]}}
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    return runner


def tick_with_supervisor_fault(runner, monkeypatch, launch):
    def supervise(args, **kwargs):
        return subprocess.Popen([sys.executable, "-I", "-c", launch, *args[4:]], **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(dependencies_module, "Popen", supervise)
        return runner.invoke(main, ["tick", "rain"])


@pytest.mark.parametrize("lookup", ["bare", "explicit", "later"])
def test_non_executable_setup_preserves_retry_and_path_order(channel, tmp_path, monkeypatch, lookup):
    tool = tmp_path / "reel-test-setup"
    tool.write_text('#!/bin/sh\necho first > "$REEL_DEPENDENCY_DIR/selected"\n')
    tool.chmod(0o600)
    later = tmp_path / "bin"
    later.mkdir()
    if lookup == "later":
        other = later / tool.name
        other.write_text('#!/bin/sh\necho later > "$REEL_DEPENDENCY_DIR/selected"\n')
        other.chmod(0o700)
    runner = start_blocking_setup(channel, tmp_path, [str(tool) if lookup == "explicit" else tool.name])
    monkeypatch.setenv("PATH", f"{tmp_path}:{later}:/bin:/usr/bin")
    video = channel / "videos/rain"
    if lookup != "later":
        failed = runner.invoke(main, ["tick", "rain"])
        assert failed.exit_code == 1, failed.output
        assert str(tool) in failed.output
        if lookup == "bare":
            assert "not executable" in failed.output
        assert VideoState.load(video).stages["write"].failures == 0
        assert not (video / "artifacts/write/script.md").exists()
        tool.chmod(0o700)
    completed = runner.invoke(main, ["tick", "rain"])
    assert completed.exit_code == 0, completed.output
    [selected] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*/selected")
    assert selected.read_text().strip() == ("later" if lookup == "later" else "first")


@pytest.mark.parametrize("reason", ["EACCES", "EAGAIN"])
def test_blocking_check_setup_launch_denied(channel, tmp_path, monkeypatch, reason):
    command = ["/bin/sh", "-c", 'touch "$REEL_DEPENDENCY_DIR/complete"']
    runner = start_blocking_setup(channel, tmp_path, command)
    launch = (
        "import errno, runpy, sys\n"
        "def deny(event, args):\n"
        f"    if event == 'subprocess.Popen' and args[1] == {command!r}:\n"
        f"        raise OSError(errno.{reason}, 'setup launch denied')\n"
        "sys.addaudithook(deny)\n"
        "runpy.run_module('reel._dependency_setup', run_name='__main__')\n"
    )

    failed = tick_with_supervisor_fault(runner, monkeypatch, launch)
    assert failed.exit_code == 1, failed.output
    assert "setup launch denied" in failed.output
    [lock] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*.lock")
    assert not lock.with_suffix(".ready").exists()
    assert not lock.with_suffix(".attempt").exists()
    assert not lock.with_suffix("").exists()
    video = channel / "videos/rain"
    assert not (video / "artifacts/write/script.md").exists()
    assert VideoState.load(video).stages["write"].failures == 0
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert (video / "artifacts/write/script.md").is_file()
    assert (lock.with_suffix("") / "complete").is_file()
    assert lock.with_suffix(".ready").is_file()


@pytest.mark.parametrize("kind", ["directory", "fifo", "invalid-format", "missing", "nonzero"])
def test_invalid_setup_command_still_consumes_blocking_retry(channel, tmp_path, kind):
    program = tmp_path / "setup"
    if kind == "directory":
        program.mkdir()
    elif kind == "fifo":
        os.mkfifo(program)
    elif kind == "invalid-format":
        program.write_text("not an executable")
        program.chmod(0o700)
    command = ["/bin/sh", "-c", "exit 17"] if kind == "nonzero" else [str(program)]
    runner = start_blocking_setup(channel, tmp_path, command)
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 1
    exhausted = runner.invoke(main, ["tick", "rain"])
    assert exhausted.exit_code == 1, exhausted.output
    assert "retries exhausted" in exhausted.output


@pytest.mark.parametrize("outcome", ["failure", "unavailable"])
@pytest.mark.parametrize("unreadable_log", [False, True])
def test_guarded_cleanup_preserves_setup_result(channel, tmp_path, monkeypatch, outcome, unreadable_log):
    protect = (
        "import os, pathlib\n"
        "nested = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'], 'nested')\n"
        "nested.mkdir()\n"
        "(nested / 'channel.yaml').write_text('protected')\n"
        "pathlib.Path('sentinel').write_text('keep inputs')\n"
    )
    command = [sys.executable, "-c", protect + "raise SystemExit(17)"]
    runner = start_blocking_setup(channel, tmp_path, command)
    launch = (
        "import errno, runpy, sys\n"
        "def deny(event, args):\n"
        f"    if event == 'subprocess.Popen' and args[1] == {command!r}:\n"
        f"        exec({protect!r})\n"
        "        raise OSError(errno.EAGAIN, 'worker unavailable')\n"
        "sys.addaudithook(deny)\n"
        "runpy.run_module('reel._dependency_setup', run_name='__main__')\n"
    )

    def fail_read(*args):
        raise OSError(errno.EIO, "setup log unreadable")

    def supervise(args, **kwargs):
        if unreadable_log:
            kwargs["stdout"].read = fail_read
        if outcome == "unavailable":
            args = [sys.executable, "-I", "-c", launch, *args[4:]]
        return subprocess.Popen(args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(dependencies_module, "Popen", supervise)
        failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "outside the channel" in failed.output
    if unreadable_log:
        assert "setup log unreadable" in failed.output
    reason = "status 17" if outcome == "failure" else "worker unavailable"
    assert reason in failed.output
    video = channel / "videos/rain"
    assert VideoState.load(video).stages["write"].failures == (1 if outcome == "failure" else 0)
    assert not (video / "artifacts/write/script.md").exists()
    [lock] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*.lock")
    assert not lock.with_suffix(".ready").exists()
    assert not lock.with_suffix(".attempt").exists()
    assert (lock.with_suffix("") / "nested/channel.yaml").read_text() == "protected"
    assert (lock.with_suffix(".inputs") / "sentinel").read_text() == "keep inputs"


def tick_with_terminal_write_error(runner, monkeypatch):
    launch = (
        "import errno, os, pathlib, runpy, sys\n"
        "sys.stderr.reconfigure(encoding='ascii')\n"
        "record = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR']).with_suffix('.attempt')\n"
        "def deny(event, args):\n"
        "    if event == 'os.rename' and args[1] == str(record):\n"
        "        raise OSError(errno.EIO, 'terminal publication denied' + '界' * 3000)\n"
        "sys.addaudithook(deny)\n"
        "runpy.run_module('reel._dependency_setup', run_name='__main__')\n"
    )
    return tick_with_supervisor_fault(runner, monkeypatch, launch)


def test_terminal_write_error_keeps_launch_reason_after_long_path(channel, tmp_path, monkeypatch):
    directory = tmp_path
    while len(bytes(directory)) < 900:
        directory /= "a" * 50
    directory.mkdir(parents=True)
    program = directory / "invalid"
    program.write_text("invalid executable")
    program.chmod(0o700)
    runner = start_blocking_setup(channel, tmp_path, [str(program)])
    failed = tick_with_terminal_write_error(runner, monkeypatch)
    assert failed.exit_code == 1, failed.output
    assert os.strerror(errno.ENOEXEC) in failed.output
    assert "terminal publication denied" in failed.output
    assert "quarantined" in failed.output


def test_failed_setup_reports_terminal_write_error_without_trusting_log(channel, tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    command = [
        "/bin/sh",
        "-c",
        'echo run >> "$1"; echo partial > "$REEL_DEPENDENCY_DIR/result"; echo keep > sentinel; exit 17',
        "--",
        str(runs),
    ]
    runner = start_blocking_setup(channel, tmp_path, command)
    failed = tick_with_terminal_write_error(runner, monkeypatch)
    assert failed.exit_code == 1, failed.output
    assert "status 17" in failed.output
    assert "terminal publication denied" in failed.output
    assert "quarantined" in failed.output
    [lock] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*.lock")
    pending = lock.with_suffix(".attempt").read_text()
    assert pending.endswith(" pending\n")
    blocked = runner.invoke(main, ["tick", "rain"])
    assert blocked.exit_code == 1, blocked.output
    assert "quarantined" in blocked.output
    assert lock.with_suffix(".attempt").read_text() == pending
    assert runs.read_text() == "run\n"
    assert (lock.with_suffix("") / "result").read_text() == "partial\n"
    assert (lock.with_suffix(".inputs") / "sentinel").read_text() == "keep\n"
    assert not lock.with_suffix(".ready").exists()
    video = channel / "videos/rain"
    assert not (video / "artifacts/write/script.md").exists()
    assert VideoState.load(video).stages["write"].failures == 0


@pytest.mark.parametrize("proof", ["missing", "pending", "invalid", "unreadable"])
def test_unconfirmed_setup_reports_bounded_supervisor_error(channel, tmp_path, monkeypatch, proof):
    runner = start_blocking_setup(channel, tmp_path, ["true"])
    launch = (
        "import errno, os, pathlib, runpy, sys\n"
        "record = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR']).with_suffix('.attempt')\n"
        f"proof = {proof!r}\n"
        "def deny(event, args):\n"
        "    if proof == 'missing':\n"
        "        if event != 'open' or args[0] != str(record) or not args[2] & os.O_EXCL: return\n"
        "    else:\n"
        "        if event != 'subprocess.Popen' or args[1][-1] != '--anchor': return\n"
        "        if proof == 'invalid': record.write_text('invalid')\n"
        "        if proof == 'unreadable':\n"
        "            record.unlink()\n"
        "            record.symlink_to(record)\n"
        "    print('discarded prefix' + 'x' * 3000, file=sys.stderr)\n"
        "    if proof != 'missing': raise SystemExit('attempt write denied')\n"
        "    raise PermissionError(errno.EACCES, 'attempt write denied')\n"
        "sys.addaudithook(deny)\n"
        "runpy.run_module('reel._dependency_setup', run_name='__main__')\n"
    )

    failed = tick_with_supervisor_fault(runner, monkeypatch, launch)
    assert failed.exit_code == 1, failed.output
    [lock] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*.lock")
    record = lock.with_suffix(".attempt")
    if proof == "missing":
        assert "No setup completion record" in failed.output
        assert not record.exists()
    elif proof == "pending":
        assert record.read_text().endswith(" pending\n")
    elif proof == "invalid":
        assert record.read_text() == "invalid"
    else:
        assert record.is_symlink()
    assert "attempt write denied" in failed.output
    assert "discarded prefix" not in failed.output
    assert not lock.with_suffix(".ready").exists()
    assert lock.with_suffix("").is_dir()
    assert lock.with_suffix(".inputs").is_dir()
    video = channel / "videos/rain"
    assert not (video / "artifacts/write/script.md").exists()
    assert VideoState.load(video).stages["write"].failures == 0


@pytest.mark.parametrize("handshake", ["late", "before-move", "eof", "unconfirmed", "before-unconfirmed"])
def test_anchor_handshake_failure_requires_confirmed_drain(channel, tmp_path, monkeypatch, handshake):
    set_max_retries(channel, 0)
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    command = ["/bin/sh", "-c", 'touch "$REEL_DEPENDENCY_DIR/complete"']
    config["dependencies"] = {"dep": {"version": "1", "command": command}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    # A delayed move leaves the killed anchor in the writer group until reaped.
    anchor = (
        "import os, time\n"
        "os.read(0, 1)\n"
        f"if {handshake.startswith('before')!r}: time.sleep(3)\n"
        "os.setpgid(0, os.getsid(0))\n"
        f"if {handshake!r} == 'eof': os.close(1)\n"
        "else:\n"
        "    time.sleep(1.25)\n"
        "    os.write(1, b'M')\n"
        "os.read(0, 1)\n"
    )
    launch = (
        "import os, runpy, subprocess, sys\n"
        "class Spawn(subprocess.Popen):\n"
        "    def __init__(self, args, **kwargs):\n"
        f"        if args[-1] == '--anchor': args = [sys.executable, '-c', {anchor!r}]\n"
        "        super().__init__(args, **kwargs)\n"
        "subprocess.Popen = Spawn\n"
        "killpg = os.killpg\n"
        "def probe(group, sig):\n"
        "    if group != 1 and not sig:\n"
        f"        if {handshake.endswith('unconfirmed')!r}: raise PermissionError\n"
        "        # Model kernels where even an unreaped zombie keeps the group visible.\n"
        "        try: os.kill(group, 0)\n"
        "        except ProcessLookupError: pass\n"
        "        else: raise PermissionError\n"
        "    killpg(group, sig)\n"
        f"if {handshake!r} not in ('late', 'eof'): os.killpg = probe\n"
        "runpy.run_module('reel._dependency_setup', run_name='__main__')\n"
    )

    def supervise(args, **kwargs):
        return subprocess.Popen([sys.executable, "-I", "-c", launch, *args[4:]], **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(dependencies_module, "Popen", supervise)
        failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    [lock] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*.lock")
    assert not lock.with_suffix(".ready").exists()
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0
    if handshake.endswith("unconfirmed"):
        assert lock.with_suffix(".attempt").read_text().endswith(" pending\n")
        blocked = runner.invoke(main, ["tick", "rain"])
        assert blocked.exit_code == 1, blocked.output
        assert "quarantined" in blocked.output
        assert lock.with_suffix(".inputs").is_dir()
        assert (lock.with_suffix("") / "complete").exists()
        return
    assert "handshake" in failed.output
    assert not lock.with_suffix(".attempt").exists()
    assert not lock.with_suffix("").exists()
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert lock.with_suffix(".ready").is_file()
    assert (lock.with_suffix("") / "complete").exists()


def test_ignored_sigchld_never_publishes_partial_setup(channel, tmp_path):
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    command = ["/bin/sh", "-c", 'touch "$REEL_DEPENDENCY_DIR/partial"; exit 17']
    config["dependencies"] = {"dep": {"version": "1", "command": command}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    start_video(tmp_path, CliRunner())
    launch = "import signal; from reel.cli import main; signal.signal(signal.SIGCHLD, signal.SIG_IGN); main()"
    tick = subprocess.run(
        [sys.executable, "-c", launch, "tick", "rain"], cwd=channel, capture_output=True, timeout=10
    )
    assert tick.returncode == 1
    assert b"status 17" in tick.stderr + tick.stdout
    [lock] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*.lock")
    assert not lock.with_suffix(".ready").exists()
    assert not lock.with_suffix("").exists()
    assert not (channel / "videos/rain/artifacts/write/script.md").exists()


@pytest.mark.parametrize(
    ("owner_signal", "fault"),
    [("SIGINT", "stopped"), ("SIGTERM", "stopped"), ("SIGINT", "proof"), ("SIGTERM", "cleanup")],
)
def test_advisory_setup_cancellation_prevents_promotion(channel, tmp_path, owner_signal, fault):
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["/bin/sh", "-c", "exit 0"]}}
    config["checks"] = {
        "policy": {"artifact": "script", "command": ["true"], "dependencies": ["dep"], "blocking": False}
    }
    config["pipelines"]["text"]["stages"].append(
        {
            "id": "next",
            "executor": "command",
            "command": ["sh", "-c", 'touch next-ran "$REEL_STAGING/next.txt"'],
            "needs": ["script"],
            "produces": {"next": {"path": "next.txt"}},
        }
    )
    manifest.write_text(yaml.safe_dump(config))
    start_video(tmp_path, CliRunner())
    # Stop after the pending record is durable, before any setup worker is spawned.
    supervisor = (
        "import os, pathlib, runpy, signal, sys\n"
        "def stop(event, args):\n"
        "    if event != 'subprocess.Popen' or args[1][-1] != '--anchor': return\n"
        "    os.kill(os.getpid(), signal.SIGSTOP)\n"
        f"    if {fault!r} == 'proof': raise SystemExit('lost proof')\n"
        f"    if {fault!r} == 'cleanup':\n"
        "        pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'], 'channel.yaml').touch()\n"
        "sys.addaudithook(stop)\n"
        "runpy.run_module('reel._dependency_setup', run_name='__main__')\n"
    )
    # The CLI process is the supervisor's parent: it can prove SIGSTOP and reap it.
    launch = (
        "import fcntl, os, pathlib, signal, subprocess, sys\n"
        "from click.testing import CliRunner\n"
        "from reel import dependencies\n"
        "from reel.cli import main\n"
        "child = None\n"
        "def spawn(args, **kwargs):\n"
        "    global child, target\n"
        "    target = pathlib.Path(kwargs['env']['REEL_DEPENDENCY_DIR'])\n"
        f"    child = subprocess.Popen([sys.executable, '-I', '-c', {supervisor!r}, *args[4:]], **kwargs)\n"
        "    _, status = os.waitpid(child.pid, os.WUNTRACED)\n"
        "    assert os.WIFSTOPPED(status)\n"
        "    assert target.with_suffix('.attempt').read_text().endswith(' pending\\n')\n"
        f"    os.kill(os.getpid(), signal.{owner_signal})\n"
        f"    if {fault!r} != 'stopped': child.send_signal(signal.SIGCONT)\n"
        "    return child\n"
        "dependencies.Popen = spawn\n"
        "try:\n"
        "    result = CliRunner().invoke(main, sys.argv[1:])\n"
        "    print(result.output, file=sys.stderr)\n"
        "    sys.exit(result.exit_code)\n"
        "finally:\n"
        "    if child is not None and child.poll() is None:\n"
        "        try:\n"
        "            assert target.with_suffix('.attempt').read_text().endswith(' pending\\n')\n"
        "            with target.with_suffix('.lock').open('rb') as lock:\n"
        "                try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "                except BlockingIOError: print('inherited lock held')\n"
        "        finally:\n"
        "            child.send_signal(signal.SIGCONT)\n"
        "            child.wait(timeout=5)\n"
    )
    tick = subprocess.run(
        [sys.executable, "-c", launch, "tick", "rain"],
        cwd=channel,
        capture_output=True,
        text=True,
        timeout=12,
    )
    assert tick.returncode != 0, tick.stdout + tick.stderr
    assert "Aborted!" in tick.stderr
    assert not (channel / "videos/rain/artifacts/write/script.md").exists()
    assert not (manifest.parent / "next-ran").exists()
    [lock] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*.lock")
    assert not lock.with_suffix(".ready").exists()
    assert lock.with_suffix("").is_dir()
    assert lock.with_suffix(".inputs").is_dir()
    if fault == "stopped":
        assert "inherited lock held" in tick.stdout
        resumed = CliRunner().invoke(main, ["tick", "rain"])
        assert resumed.exit_code == 0, resumed.output
        assert lock.with_suffix(".ready").is_file()
        assert not lock.with_suffix(".attempt").exists()
        assert (channel / "videos/rain/artifacts/write/script.md").is_file()
        assert (manifest.parent / "next-ran").is_file()
    elif fault == "proof":
        assert lock.with_suffix(".attempt").read_text().endswith(" pending\n")
    else:
        assert (lock.with_suffix("") / "channel.yaml").is_file()


def test_interrupt_during_setup_revalidation_survives_cleanup_error(channel, tmp_path, monkeypatch):
    pack = channel / "packs/demo"
    source = pack / "input"
    source.write_text("version")
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {
        "dep": {
            "version": "1",
            "command": ["sh", "-c", 'cd "$REEL_DEPENDENCY_DIR" && mkdir nested && touch nested/channel.yaml'],
            "uses": ["input"],
        }
    }
    config["checks"] = {
        "policy": {"artifact": "script", "command": ["true"], "dependencies": ["dep"], "blocking": False}
    }
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    directory = resolve_cache_root(channel) / "dependencies/dep/1"
    original = Path.open

    def interrupt(path, *args, **kwargs):
        if path == source and any(directory.glob("*/nested/channel.yaml")):
            fault.undo()
            raise KeyboardInterrupt
        return original(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "open", interrupt)
        result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code != 0, result.output
    assert "Aborted!" in result.output
    assert not (channel / "videos/rain/artifacts/write/script.md").exists()
    assert not list(directory.glob("*.ready"))
    assert any(directory.glob("*/nested/channel.yaml"))


@pytest.mark.parametrize("stop", ["SIGTERM", "SIGINT", "terminate", "kill", "custom"])
def test_interruption_never_releases_the_cache_to_a_second_writer(channel, tmp_path, stop):
    pack = channel / "packs/demo"
    (pack / "setup.py").write_text(
        "import fcntl, os, pathlib, subprocess, sys, time\n"
        f"root = pathlib.Path({str(tmp_path)!r})\n"
        "target = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'])\n"
        "writer = (root / 'writer').open('a')\n"
        "fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "assert not (target / 'partial').exists()\n"
        "if not (root / 'started').exists() and not (root / 'release').exists():\n"
        "    (target / 'partial').touch()\n"
        "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
        "                     pass_fds=(writer.fileno(),))\n"
        f"    if {stop!r} == 'custom':\n"
        "        import signal\n"
        "        os.kill(os.getppid(), signal.SIGSTOP)\n"
        "        (root / 'supervisor').write_text(str(os.getppid()))\n"
        "    (root / 'started').touch()\n"
        "    while not (root / 'release').exists(): time.sleep(0.02)\n"
        "(target / 'complete').touch()\n"
    )
    manifest = yaml.safe_load((pack / "pack.yaml").read_text())
    manifest["dependencies"] = {
        "dep": {"version": "1", "command": [sys.executable, "setup.py"], "uses": ["setup.py"]}
    }
    manifest["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest))
    runner = CliRunner()
    start_video(tmp_path, runner)
    launch = "from reel.cli import main; main()"
    if stop == "custom":
        launch = (
            "import signal\n"
            "def interrupt(*args): raise KeyboardInterrupt\n"
            "signal.signal(signal.SIGINT, interrupt)\n"
        ) + launch
    if stop in {"SIGTERM", "SIGINT"}:
        # Deliver the signal after fork but before Popen returns to its caller.
        launch = (
            "import os, signal, subprocess, reel.dependencies\n"
            "def launch(*args, **kwargs):\n"
            "    process = subprocess.Popen(*args, **kwargs)\n"
            f"    os.kill(os.getpid(), signal.{stop})\n"
            "    return process\n"
            "reel.dependencies.Popen = launch\n"
        ) + launch
    if stop == "kill":
        other = copytree(channel, tmp_path / "other")
    tick = subprocess.Popen([sys.executable, "-c", launch, "tick", "rain"], cwd=channel)
    try:
        if stop in {"terminate", "kill", "custom"}:
            deadline = monotonic() + 10
            while not (tmp_path / "started").exists() and tick.poll() is None and monotonic() < deadline:
                sleep(0.02)
            assert (tmp_path / "started").exists()
            if stop == "kill":
                tick.kill()
            elif stop == "custom":
                tick.send_signal(signal.SIGINT)
            else:
                tick.terminate()
        assert tick.wait(timeout=5) != 0
        [lock] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*.lock")
        assert not lock.with_suffix(".ready").exists()
        if stop == "kill":
            # Do not release setup: both it and its child must lose the writer
            # lock before the second channel can finish a clean rebuild.
            second = subprocess.run(
                [sys.executable, "-c", launch, "tick", "rain"], cwd=other, timeout=10, check=False
            )
            assert second.returncode == 0
            assert (lock.with_suffix("") / "complete").is_file()
        elif stop == "custom":
            with (tmp_path / "writer").open("a") as writer, pytest.raises(BlockingIOError):
                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert (lock.with_suffix("") / "partial").is_file()
            assert (lock.with_suffix(".inputs") / "setup.py").is_file()
            assert lock.with_suffix(".attempt").read_text().endswith(" pending\n")
        else:
            assert not lock.with_suffix("").exists()
    finally:
        if (tmp_path / "supervisor").exists():
            os.kill(int((tmp_path / "supervisor").read_text()), signal.SIGCONT)
        (tmp_path / "release").touch()
        if tick.poll() is None:
            tick.kill()
            tick.wait(timeout=5)
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert lock.with_suffix(".ready").exists()


def test_cache_in_another_channel_is_rejected_before_writing(channel, tmp_path, monkeypatch):
    runner = CliRunner()
    other = tmp_path / "other"
    assert runner.invoke(main, ["init", str(other)]).exit_code == 0
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["true"]}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    start_video(tmp_path, runner)
    monkeypatch.setenv(CACHE_DIR_ENV, str(other / "nested/cache"))
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "outside the channel" in failed.output
    assert not (other / "nested").exists()
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0


@pytest.mark.parametrize("location", ["name", "version", "target", "inputs", "nested", "ready"])
def test_generated_cache_paths_preserve_other_channels(channel, tmp_path, location):
    runner = CliRunner()
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["true"]}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    start_video(tmp_path, runner)
    directory = resolve_cache_root(channel) / "dependencies/dep/1"
    digest = dependency_digest(pack, "dep", "1", ("true",), ())
    target = directory / digest
    other = {
        "name": directory.parent,
        "version": directory,
        "target": target,
        "inputs": target.with_suffix(".inputs"),
        "nested": target / "nested",
        "ready": target,
    }[location]
    other.parent.mkdir(parents=True)
    assert runner.invoke(main, ["init", str(other)]).exit_code == 0
    if location == "ready":
        target.with_suffix(".ready").write_text(f"{digest}\n")
    before = set(other.rglob("*"))
    blocked = runner.invoke(main, ["tick", "rain"])
    assert blocked.exit_code == 1, blocked.output
    assert "outside the channel" in blocked.output
    assert set(other.rglob("*")) == before
    if location != "nested":
        assert not target.with_suffix(".lock").exists()
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0


def test_missing_setup_in_other_pipeline_does_not_block_production(channel, tmp_path):
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["true"], "uses": ["missing"]}}
    stage = config["pipelines"]["text"]["stages"][0]
    config["pipelines"]["long"] = {"stages": [{**stage, "dependencies": ["dep"]}]}
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert (channel / "videos/rain/artifacts/write/script.md").is_file()
    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 1
    assert "Dependency 'dep' uses missing" in checked.output


@pytest.mark.parametrize("through_missing", [False, True])
def test_cache_dir_inside_channel_is_rejected_without_burning_retries(
    channel, tmp_path, monkeypatch, through_missing
):
    pack = channel / "packs/demo"
    (pack / "setup.sh").write_text("true\n", encoding="utf-8")
    manifest = yaml.safe_load((pack / "pack.yaml").read_text(encoding="utf-8"))
    manifest["dependencies"] = {
        "dep": {"version": "1.0", "command": ["sh", "setup.sh"], "uses": ["setup.sh"]}
    }
    manifest["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

    runner = CliRunner()
    start_video(tmp_path, runner)
    base = channel.parent / "missing" / ".." / channel.name if through_missing else channel
    monkeypatch.setenv(CACHE_DIR_ENV, str(base / ".local-cache"))
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "outside the channel" in failed.output
    assert not (channel / ".local-cache").exists()
    state = VideoState.load(channel / "videos/rain")
    assert state.stages["write"].failures == 0


@pytest.mark.parametrize("blocking", [True, False])
def test_check_cache_configuration_does_not_exhaust_retries(channel, tmp_path, monkeypatch, blocking):
    set_max_retries(channel, 0)
    manifest = channel / "packs/demo/pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    pack["dependencies"] = {"dep": {"version": "1", "command": ["true"]}}
    pack["checks"] = {
        "policy": {"artifact": "script", "command": ["true"], "dependencies": ["dep"], "blocking": blocking}
    }
    manifest.write_text(yaml.safe_dump(pack))
    runner = CliRunner()
    start_video(tmp_path, runner)
    with monkeypatch.context() as invalid:
        invalid.setenv(CACHE_DIR_ENV, str(channel / "cache"))
        result = runner.invoke(main, ["tick", "rain"])
    assert "outside the channel" in result.output
    assert result.exit_code == (1 if blocking else 0)
    official = channel / "videos/rain/artifacts/write/script.md"
    assert official.exists() is not blocking
    if blocking:
        resumed = runner.invoke(main, ["tick", "rain"])
        assert resumed.exit_code == 0, resumed.output
        assert official.is_file()


@pytest.mark.parametrize("blocking", [True, False])
@pytest.mark.parametrize("fault", ["missing", "unreadable"])
def test_unavailable_dependency_input_preserves_check_retries(channel, tmp_path, blocking, fault):
    set_max_retries(channel, 0)
    manifest = channel / "packs/demo/pack.yaml"
    source = manifest.parent / "version"
    source.write_text("original")
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["true"], "uses": ["version"]}}
    config["checks"] = {
        "policy": {"artifact": "script", "command": ["true"], "dependencies": ["dep"], "blocking": blocking}
    }
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    if fault == "missing":
        source.unlink()
        diagnostic = "Dependency 'dep' uses missing or invalid file 'version'"
    else:
        source.chmod(0)
        diagnostic = "Cannot read dependency 'dep' input 'version'"
    try:
        checked = runner.invoke(main, ["check"])
        assert checked.exit_code == 1, checked.output
        assert diagnostic in checked.output
        result = runner.invoke(main, ["tick", "rain"])
    finally:
        if fault == "missing":
            source.write_text("original")
        else:
            source.chmod(0o600)
    assert result.exit_code == (1 if blocking else 0), result.output
    assert diagnostic in result.output
    assert runner.invoke(main, ["check"]).exit_code == 0
    video = channel / "videos/rain"
    assert VideoState.load(video).stages["write"].failures == 0
    official = video / "artifacts/write/script.md"
    assert official.exists() is not blocking
    if blocking:
        resumed = runner.invoke(main, ["tick", "rain"])
        assert resumed.exit_code == 0, resumed.output
        assert official.is_file()


@pytest.mark.parametrize("missing", [False, True])
def test_blocking_check_bare_setup_path_access(channel, tmp_path, monkeypatch, missing):
    import errno
    import os

    set_max_retries(channel, 0)
    tools = tmp_path / "tools"
    tools.mkdir()
    program = tools / "prepare-tool"
    if not missing:
        program.write_text("#!/bin/sh\nexit 0\n")
        program.chmod(0o700)
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["pipelines"]["text"]["stages"][0]["command"] = [
        "/bin/sh",
        "-c",
        'echo ok > "$REEL_STAGING/script.md"',
    ]
    config["dependencies"] = {"dep": {"version": "1", "command": [program.name]}}
    config["checks"] = {
        "policy": {"artifact": "script", "command": ["/bin/sh", "-c", "exit 0"], "dependencies": ["dep"]}
    }
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    monkeypatch.setenv("PATH", str(tools))
    stat = os.stat

    def deny_lookup(path, *args, **kwargs):
        if not isinstance(path, int) and os.fspath(path) == str(program):
            raise PermissionError(errno.EACCES, "Permission denied", str(program))
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if not missing:
            patch.setattr(os, "stat", deny_lookup)
        failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    video = channel / "videos/rain"
    failures = VideoState.load(video).stages["write"].failures
    if missing:
        assert "could not start: 'prepare-tool' not found." in failed.output
        assert failures == 1
        return
    assert f"Cannot inspect executable {program}" in failed.output
    assert failures == 0
    assert not (video / "artifacts/write/script.md").exists()
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert (video / "artifacts/write/script.md").read_text() == "ok\n"


@pytest.mark.parametrize("fault", ["permission", "io", "supervisor", "advisory", "loop"])
def test_check_dependency_executable_inspection(channel, tmp_path, monkeypatch, fault):
    set_max_retries(channel, 0)
    directory = tmp_path / "tools"
    directory.mkdir()
    program = directory / "setup"
    program.write_text("#!/bin/sh\nexit 0\n")
    program.chmod(0o700)
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": [str(program)]}}
    config["checks"] = {
        "policy": {
            "artifact": "script",
            "command": ["true"],
            "dependencies": ["dep"],
            "blocking": fault != "advisory",
        }
    }
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    resolve = Path.resolve

    def fail_inspection(path, *args, **kwargs):
        if path == program:
            raise OSError(errno.EIO, "Input/output error")
        return resolve(path, *args, **kwargs)

    def deny_at_launch(*args, **kwargs):
        directory.chmod(0)
        return subprocess.Popen(*args, **kwargs)

    with monkeypatch.context() as patch:
        if fault == "io":
            patch.setattr(Path, "resolve", fail_inspection)
        elif fault == "supervisor":
            patch.setattr(dependencies_module, "Popen", deny_at_launch)
        elif fault == "loop":
            program.unlink()
            program.symlink_to(program)
        else:
            directory.chmod(0)
        try:
            result = runner.invoke(main, ["tick", "rain"])
        finally:
            directory.chmod(0o700)
    assert result.exit_code == (0 if fault == "advisory" else 1), result.output
    video = channel / "videos/rain"
    failures = VideoState.load(video).stages["write"].failures
    if fault == "loop":
        assert "Cannot resolve executable" in result.output
        assert failures == 1
        return
    assert "Cannot inspect executable" in result.output
    assert str(program) in result.output
    assert failures == 0
    official = video / "artifacts/write/script.md"
    if fault != "advisory":
        assert not official.exists()
        resumed = runner.invoke(main, ["tick", "rain"])
        assert resumed.exit_code == 0, resumed.output
    assert official.is_file()


@pytest.mark.parametrize("fault", ["escape", "directory", "traversal"])
def test_invalid_dependency_input_is_not_a_transient_prerequisite(channel, tmp_path, fault):
    manifest = channel / "packs/demo/pack.yaml"
    source = manifest.parent / "input"
    name = "input"
    if fault == "escape":
        source.symlink_to(tmp_path / "missing-outside")
    elif fault == "directory":
        source.mkdir()
    else:
        name = "../input"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["true"], "uses": [name]}}
    config["checks"] = {"policy": {"artifact": "script", "command": ["true"], "dependencies": ["dep"]}}
    runner = CliRunner()
    start_video(tmp_path, runner)
    manifest.write_text(yaml.safe_dump(config))
    diagnostic = "Expected a relative path" if fault == "traversal" else "uses missing or invalid file"
    for command in (["check"], ["tick", "rain"]):
        result = runner.invoke(main, command)
        assert result.exit_code == 1, result.output
        assert diagnostic in result.output
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 1


@pytest.mark.parametrize("denied", ["permission", "io"])
def test_unreadable_marker_preserves_blocking_check_cache(channel, tmp_path, monkeypatch, denied):
    set_max_retries(channel, 0)
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["false"]}}
    config["checks"] = {"policy": {"artifact": "script", "command": ["true"], "dependencies": ["dep"]}}
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    directory = resolve_cache_root(channel) / "dependencies/dep/1"
    digest = dependency_digest(pack, "dep", "1", ("false",), ())
    target = directory / digest
    target.mkdir(parents=True)
    payload = target / "payload"
    payload.write_text("shared")
    marker = target.with_suffix(".ready")
    marker.write_text(f"{digest}\n")
    original = marker.stat().st_ino
    open_fd = dependencies_module.open_fd

    def fail_read(path, *args):
        if path == marker:
            raise OSError(5, "Input/output error")
        return open_fd(path, *args)

    with monkeypatch.context() as fault:
        if denied == "permission":
            marker.chmod(0)
        else:
            fault.setattr(dependencies_module, "open_fd", fail_read)
        try:
            failed = runner.invoke(main, ["tick", "rain"])
        finally:
            if marker.exists():
                marker.chmod(0o600)
    assert failed.exit_code == 1, failed.output
    assert "dependency cache" in failed.output
    assert payload.read_text() == "shared"
    assert marker.stat().st_ino == original
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output


@pytest.mark.parametrize("denied", ["inspection", "intermediate", "creation"])
def test_cache_permissions_do_not_exhaust_blocking_check_retries(channel, tmp_path, denied):
    set_max_retries(channel, 0)
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["true"]}}
    config["checks"] = {"policy": {"artifact": "script", "command": ["true"], "dependencies": ["dep"]}}
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    cache = resolve_cache_root(channel)
    directory = cache / "dependencies/dep/1"
    directory.mkdir(parents=True)
    digest = dependency_digest(pack, "dep", "1", ("true",), ())
    (directory / f"{digest}.lock").touch()
    restricted = {
        "inspection": cache.parent / "private",
        "intermediate": cache / "dependencies",
        "creation": directory,
    }[denied]
    if denied == "inspection":
        restricted.mkdir()
    original_mode = restricted.stat().st_mode
    with pytest.MonkeyPatch.context() as env:
        if denied == "inspection":
            env.setenv(CACHE_DIR_ENV, str(restricted / "cache"))
        restricted.chmod(0o555 if denied == "creation" else 0o000)
        try:
            failed = runner.invoke(main, ["tick", "rain"])
        finally:
            restricted.chmod(original_mode)
        assert failed.exit_code == 1
        assert "dependency cache" in failed.output
        assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0
        resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert (channel / "videos/rain/artifacts/write/script.md").is_file()


@pytest.mark.parametrize("name", ["config/channel.yaml", "config/Channel.yaml"])
def test_snapshot_accepts_declared_marker_aliases(channel, tmp_path, name):
    pack = channel / "packs/demo"
    (pack / "config").mkdir()
    (pack / name).write_text("setting: true")
    uses = [name, f"./{name}"]
    if (pack / name.lower()).exists():
        uses.append(name.lower())
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["test", "-f", name], "uses": uses}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    assert runner.invoke(main, ["check"]).exit_code == 0
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert (channel / "videos/rain/artifacts/write/script.md").is_file()


@pytest.mark.parametrize("name", ["channel.yaml", "config/channel.yaml"])
@pytest.mark.parametrize(
    "scenario", ["reuse", "foreign", "replace", "rewrite", "interrupted", "copy", "exposed", "removal"]
)
def test_declared_channel_input_preserves_real_channels(channel, tmp_path, name, scenario):
    pack = channel / "packs/demo"
    source = pack / name
    source.parent.mkdir(exist_ok=True)
    source.write_text("max_retries: 2\n")
    counter = tmp_path / "prepared"
    (pack / "setup.py").write_text(
        "import os, pathlib, signal\n"
        f"marker = pathlib.Path({name!r})\n"
        f"counter = pathlib.Path({str(counter)!r})\n"
        f"scenario = {scenario!r}\n"
        "if scenario == 'replace':\n"
        "    directory = marker.absolute().parent\n"
        "    moved = directory.with_name(directory.name + '.old')\n"
        "    directory.rename(moved)\n"
        "    directory.mkdir()\n"
        "    # Replacing the snapshot root leaves the process cwd in the old tree.\n"
        "    marker = (moved / 'channel.yaml').rename(directory / 'channel.yaml')\n"
        "    (directory / 'valuable').touch()\n"
        "if scenario == 'rewrite': marker.write_text('changed')\n"
        "if scenario == 'interrupted' and not counter.exists():\n"
        "    counter.touch()\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "pathlib.Path('scratch').write_text('ok')\n"
        "with counter.open('a') as stream: stream.write('x')\n"
        "pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'], 'payload').write_bytes(marker.read_bytes())\n"
    )
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    command = [sys.executable, "setup.py"]
    uses = sorted(["setup.py", name])
    config["dependencies"] = {"dep": {"version": "1", "command": command, "uses": uses}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    assert runner.invoke(main, ["check"]).exit_code == 0
    start_video(tmp_path, runner)
    digest = dependency_digest(pack, "dep", "1", tuple(command), tuple(uses))
    target = resolve_cache_root(channel) / "dependencies/dep/1" / digest
    snapshot = target.with_suffix(".inputs")
    marker = snapshot / name
    if scenario in {"copy", "exposed", "removal"}:
        # Simulate abrupt CLI death at the filesystem boundary, including
        # after the marker is unlinked but before its parent is removed.
        launch = (
            "import os, sys\n"
            "from reel.cli import main\n"
            f"scenario = {scenario!r}\n"
            "def interrupt(event, args):\n"
            "    if event == 'os.link' and scenario == 'copy': os._exit(77)\n"
            "    if event == 'subprocess.Popen' and scenario == 'exposed' and "
            "'.inputs' in str(args[2]): os._exit(77)\n"
            "    if event == 'os.rmdir' and scenario == 'removal' and "
            "('.inputs' in str(args[0]) or str(args[0]) == 'config'): os._exit(77)\n"
            "sys.addaudithook(interrupt)\n"
            "main()\n"
        )
        killed = subprocess.run([sys.executable, "-c", launch, "tick", "rain"], cwd=channel, timeout=10)
        assert killed.returncode == 77
        assert not target.with_suffix(".ready").exists()
    if scenario == "foreign":
        assert runner.invoke(main, ["init", str(marker.parent)]).exit_code == 0
        assert marker.read_bytes() == source.read_bytes()
    result = runner.invoke(main, ["tick", "rain"])
    if scenario in {"foreign", "replace", "rewrite"}:
        assert result.exit_code == 1, result.output
        assert not target.with_suffix(".ready").exists()
        assert marker.is_file()
        if scenario == "foreign":
            assert (marker.parent / ".git").is_dir()
            assert not counter.exists()
        elif scenario == "replace":
            assert (marker.parent / "valuable").is_file()
            assert (target / "payload").read_bytes() == source.read_bytes()
        else:
            assert marker.read_text() == "changed"
        assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0
        return
    if scenario == "interrupted":
        assert result.exit_code == 1, result.output
        assert not target.with_suffix(".ready").exists()
        result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert not snapshot.exists()
    assert (target / "payload").read_bytes() == source.read_bytes()
    (channel / "videos/rain/brief.md").write_text("new brief")
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert counter.read_text() == ("xx" if scenario == "removal" else "x")


@pytest.mark.parametrize("record", ["missing", "invalid", "symlink"])
def test_unverified_cleanup_claim_protects_both_trees(channel, tmp_path, record):
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["true"]}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    directory = resolve_cache_root(channel) / "dependencies/dep/1"
    target = directory / dependency_digest(pack, "dep", "1", ("true",), ())
    snapshot = target.with_suffix(".inputs")
    claimed = target.with_suffix(".removing") / target.name
    for tree in (snapshot, claimed):
        tree.mkdir(parents=True)
        (tree / "keep").touch()
    journal = claimed.with_name(claimed.name + ".identity")
    if record == "invalid":
        journal.write_text("incomplete")
    elif record == "symlink":
        external = tmp_path / "external"
        info = claimed.stat()
        external.write_text(f"{info.st_dev}:{info.st_ino}\n")
        journal.symlink_to(external)
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert str(claimed) in failed.output
    assert (snapshot / "keep").is_file()
    assert (claimed / "keep").is_file()
    assert not target.exists()
    assert not target.with_suffix(".ready").exists()
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0


@pytest.mark.parametrize("tree", ["target", "snapshot"])
@pytest.mark.parametrize("occupied", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
def test_cleanup_restores_swapped_channel_without_clobber(
    channel, tmp_path, monkeypatch, tree, occupied, interrupted
):
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": ["true"]}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    other = tmp_path / "other"
    assert runner.invoke(main, ["init", str(other)]).exit_code == 0
    identity = other.stat().st_ino
    directory = resolve_cache_root(channel) / "dependencies/dep/1"
    target = directory / dependency_digest(pack, "dep", "1", ("true",), ())
    snapshot = target.with_suffix(".inputs")
    for path in (snapshot, target):
        path.mkdir(parents=True)
        (path / "keep").touch()
    source, sibling = (target, snapshot) if tree == "target" else (snapshot, target)
    claim = target.with_suffix(".removing")
    claimed = claim / source.name
    rename = Path.rename
    replacement = None

    def swap(path, destination):
        nonlocal replacement
        if path == source and destination == claimed:
            rename(source, tmp_path / "original")
            rename(other, source)
            result = rename(path, destination)
            if occupied:
                source.mkdir()
                replacement = source.stat().st_ino
            if interrupted:
                raise KeyboardInterrupt
            return result
        return rename(path, destination)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "rename", swap)
        failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    if interrupted:
        assert claimed.stat().st_ino == identity
        failed = runner.invoke(main, ["tick", "rain"])
        assert failed.exit_code == 1, failed.output
    restored = claimed if occupied else source
    assert restored.stat().st_ino == identity
    assert (restored / "channel.yaml").is_file()
    assert (restored / ".git").is_dir()
    if occupied:
        assert source.stat().st_ino == replacement
        assert str(claimed) in failed.output
        assert str(source) in failed.output
    assert (sibling / "keep").exists() or (claim / sibling.name / "keep").exists()
    assert not target.with_suffix(".ready").exists()
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0


@pytest.mark.parametrize(
    "lookup", ["absolute", "symlink", "hardlink", "case", "path", "path-alias", "outward", "loop", "retarget"]
)
def test_setup_rejects_live_pack_executable(channel, tmp_path, monkeypatch, lookup):
    pack = channel / "packs/demo"
    script = pack / "live-tool"
    ran = tmp_path / "ran"
    script.write_text('#!/bin/sh\ntouch "$1"\n')
    script.chmod(0o755)
    alias = tmp_path / script.name
    if lookup == "hardlink":
        alias.hardlink_to(script)
    else:
        alias.symlink_to(script)
    program = str(script)
    if lookup == "outward":
        outward = pack / "outward"
        outward.symlink_to("/bin/true")
        program = str(outward)
    elif lookup == "loop":
        loop = tmp_path / "loop"
        loop.symlink_to(loop)
        program = str(loop)
    elif lookup == "retarget":
        alias.unlink()
        alias.symlink_to("/bin/true")
        program = str(alias)

        def launch(*args, **kwargs):
            alias.unlink()
            alias.symlink_to(script)
            return subprocess.Popen(*args, **kwargs)

        monkeypatch.setattr(dependencies_module, "Popen", launch)
    elif lookup == "case":
        program = str(pack.with_name("DEMO") / script.name)
        if not Path(program).exists():
            pytest.skip("Case-sensitive filesystem")
    elif lookup in {"symlink", "hardlink"}:
        program = str(alias)
    elif lookup.startswith("path"):
        monkeypatch.setenv("PATH", f"{pack if lookup == 'path' else tmp_path}:{os.environ['PATH']}")
        program = script.name
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {"dep": {"version": "1", "command": [program, str(ran)], "uses": [script.name]}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    runner = CliRunner()
    start_video(tmp_path, runner)
    manifest.write_text(yaml.safe_dump(config))
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1, result.output
    diagnostic = "Cannot resolve executable" if lookup == "loop" else "snapshot-relative"
    assert diagnostic in result.output
    if lookup in {"loop", "outward"}:
        checked = runner.invoke(main, ["check"])
        assert checked.exit_code == 1, checked.output
        assert diagnostic in checked.output
        if lookup == "loop":
            assert program in checked.output
    assert not ran.exists()
    assert not list(resolve_cache_root(channel).rglob("*.ready"))


@pytest.mark.parametrize("entry", ["bin", ""])
def test_setup_path_search_does_not_split_snapshot_at_colon(channel, tmp_path, monkeypatch, entry):
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    script = Path(entry) / "setup"
    for path, value in ((tmp_path / "cache/setup", "decoy"), (pack / script, "snapshot")):
        path.parent.mkdir(exist_ok=True)
        path.write_text(f'#!/bin/sh\necho {value} > "$REEL_DEPENDENCY_DIR/payload"\n')
        path.chmod(0o755)
    config["dependencies"] = {"dep": {"version": "1", "command": ["setup"], "uses": [str(script)]}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    monkeypatch.setenv(CACHE_DIR_ENV, str(tmp_path / "cache:local"))
    monkeypatch.setenv("PATH", f"{entry}:{os.environ['PATH']}")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    [payload] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*/payload")
    assert payload.read_text() == "snapshot\n"


@pytest.mark.parametrize("lookup", ["absolute", "path"])
def test_setup_preserves_symlinked_venv_prefix(channel, tmp_path, monkeypatch, lookup):
    venv = tmp_path / "venv"
    EnvBuilder(symlinks=True).create(venv)
    interpreter = venv / "bin/python"
    assert interpreter.is_symlink()
    program = str(interpreter)
    if lookup == "path":
        monkeypatch.setenv("PATH", f"{interpreter.parent}:{os.environ['PATH']}")
        program = "python"
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    command = [
        program,
        "-c",
        "import os, pathlib, sys; "
        "pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'], 'prefix').write_text(sys.prefix)",
    ]
    config["dependencies"] = {"dep": {"version": "1", "command": command}}
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    [prefix] = (resolve_cache_root(channel) / "dependencies/dep/1").glob("*/prefix")
    assert Path(prefix.read_text()).samefile(venv)


def test_setup_uses_verified_executable_snapshot_during_transient_pack_edit(channel, tmp_path):
    pack = channel / "packs/demo"
    (pack / "tools").mkdir()
    script = pack / "tools/setup"
    script.write_text(
        "#!/bin/sh\n"
        "set -e\n"
        'printf changed > "$1"\n'
        'cat version > "$REEL_DEPENDENCY_DIR/payload"\n'
        'printf original > "$1"\n'
        "test ! -e pack.yaml\n"
    )
    script.chmod(0o755)
    version = pack / "version"
    version.write_text("original")
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {
        "tool": {
            "version": "1",
            "command": ["./tools/setup", str(version)],
            "uses": ["tools/setup", "version"],
        }
    }
    config["pipelines"]["text"]["stages"][0]["dependencies"] = ["tool"]
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    [payload] = (resolve_cache_root(channel) / "dependencies/tool/1").glob("*/payload")
    assert payload.read_text() == "original"
    script.chmod(0o644)
    assert "write: stale" in runner.invoke(main, ["status", "rain"]).output


@pytest.mark.parametrize("when", ["before", "during"])
def test_setup_cannot_publish_a_cache_for_changed_inputs(channel, tmp_path, when):
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    (pack / "version").write_text("original")
    change = ["sh", "-c", 'echo changed > "$1"', "--", str(pack / "version")]
    config["dependencies"] = {
        "tool": {
            "version": "1",
            "command": change if when == "during" else ["touch", str(pack / "ran")],
            "uses": ["version"],
        }
    }
    names = ["tool"]
    if when == "before":
        config["dependencies"]["first"] = {"version": "1", "command": change}
        names.insert(0, "first")
    config["pipelines"]["text"]["stages"][0]["dependencies"] = names
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1
    assert "Dependency 'tool' inputs changed" in result.output
    assert not (pack / "ran").exists()
    directory = resolve_cache_root(channel) / "dependencies/tool/1"
    assert not list(directory.glob("*.ready"))
    assert not any(path.is_dir() for path in directory.iterdir())


def test_cache_inside_case_aliased_channel_is_rejected(channel, monkeypatch):
    alias = channel.with_name(channel.name.swapcase())
    if not alias.exists() or not alias.samefile(channel):
        pytest.skip("Case-sensitive filesystem")
    monkeypatch.setenv(CACHE_DIR_ENV, str(alias / "cache"))
    with pytest.raises(StagePrerequisiteError, match="outside the channel"):
        resolve_cache_root(channel)


def test_default_cache_root_uses_xdg_or_home(tmp_path, monkeypatch):
    channel_dir = tmp_path / "channel"
    channel_dir.mkdir()
    monkeypatch.delenv(CACHE_DIR_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    assert resolve_cache_root(channel_dir) == (tmp_path / "home/.cache/reel").resolve()

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert resolve_cache_root(channel_dir) == (tmp_path / "xdg/reel").resolve()


@pytest.mark.parametrize("nested", [False, True])
def test_symlinked_cache_dir_is_rejected(channel, tmp_path, monkeypatch, nested):
    real_cache = tmp_path / "real-cache"
    real_cache.mkdir()
    symlink_cache = tmp_path / "link-cache"
    symlink_cache.symlink_to(real_cache)
    if nested:
        symlink_cache /= "cache"
        symlink_cache.mkdir()
    monkeypatch.setenv(CACHE_DIR_ENV, str(symlink_cache))

    pack = channel / "packs/demo"
    (pack / "setup.sh").write_text("true\n", encoding="utf-8")
    manifest = yaml.safe_load((pack / "pack.yaml").read_text(encoding="utf-8"))
    manifest["dependencies"] = {
        "dep": {"version": "1.0", "command": ["sh", "setup.sh"], "uses": ["setup.sh"]}
    }
    manifest["pipelines"]["text"]["stages"][0]["dependencies"] = ["dep"]
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

    runner = CliRunner()
    start_video(tmp_path, runner)
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "symbolic link" in failed.output
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0


def test_review_stage_cannot_declare_pack_dependencies(channel):
    pack = channel / "packs/demo"
    (pack / "setup.sh").write_text("true\n", encoding="utf-8")
    (pack / "write.md").write_text("Write script.\n", encoding="utf-8")
    (pack / "review.md").write_text("Review script.\n", encoding="utf-8")
    (pack / "rubric.md").write_text("Check claims.\n", encoding="utf-8")
    (pack / "severities.yaml").write_text("severities:\n  claim: blocker\n", encoding="utf-8")
    manifest = {
        "dependencies": {"dep": {"version": "1.0", "command": ["sh", "setup.sh"], "uses": ["setup.sh"]}},
        "pipelines": {
            "text": {
                "stages": [
                    {
                        "id": "write",
                        "executor": "agent",
                        "agent": "codex",
                        "model": "gpt-maker",
                        "prompt": "write.md",
                        "gate": "g2",
                        "review": "review-write",
                        "needs": ["brief"],
                        "produces": {"script": {"path": "script.md"}},
                    },
                    {
                        "id": "review-write",
                        "executor": "agent",
                        "agent": "codex",
                        "model": "gpt-judge",
                        "prompt": "review.md",
                        "uses": ["rubric.md", "severities.yaml"],
                        "rubric": {"criteria": "rubric.md", "severities": "severities.yaml"},
                        "dependencies": ["dep"],
                        "needs": ["script"],
                        "produces": {"review": {"path": "review.json"}},
                    },
                ]
            }
        },
    }
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code == 1
    assert "Review stage 'review-write' cannot use pack dependencies" in result.output


def test_foreach_stage_prepares_dependency_once_across_items_and_check_revalidates_on_version_bump(
    channel, tmp_path
):
    counter = tmp_path / "renderer-preps.txt"
    pack = channel / "packs/demo"
    (pack / "prepare_dep.py").write_text(
        "import os, pathlib\n"
        f"counter = pathlib.Path({str(counter)!r})\n"
        "name = os.environ['REEL_DEPENDENCY_NAME']\n"
        "ver = os.environ['REEL_DEPENDENCY_VERSION']\n"
        "with counter.open('a', encoding='utf-8') as handle:\n"
        "    handle.write(f'{name}:{ver}\\n')\n"
        "target = pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'])\n"
        "(target / 'version.txt').write_text(ver, encoding='utf-8')\n",
        encoding="utf-8",
    )
    (pack / "plan.py").write_text(
        "import json, os, pathlib\n"
        "items = [{'id': 's1', 'data': {'title': 'one'}}, {'id': 's2', 'data': {'title': 'two'}}]\n"
        "pathlib.Path(os.environ['REEL_STAGING'], 'scenes.json').write_text(json.dumps(items))\n",
        encoding="utf-8",
    )
    (pack / "render_scene.py").write_text(
        "import json, os, pathlib\n"
        "dep = pathlib.Path(json.loads(os.environ['REEL_DEPENDENCIES'])['renderer'])\n"
        "item = json.loads(pathlib.Path(os.environ['REEL_ITEM']).read_text(encoding='utf-8'))\n"
        "engine = (dep / 'version.txt').read_text(encoding='utf-8')\n"
        "out = f\"{item['id']}:{engine}\\n\"\n"
        "pathlib.Path(os.environ['REEL_STAGING'], 'scene.txt').write_text(out, encoding='utf-8')\n",
        encoding="utf-8",
    )
    (pack / "check_engine.py").write_text(
        "import json, os, pathlib, sys\n"
        "dep = pathlib.Path(json.loads(os.environ['REEL_DEPENDENCIES'])['validator'])\n"
        "expected = (dep / 'version.txt').read_text(encoding='utf-8')\n"
        "actual = pathlib.Path(os.environ['REEL_ARTIFACT']).read_text(encoding='utf-8').strip()\n"
        "sys.exit(0 if actual.endswith(':' + expected) else 1)\n",
        encoding="utf-8",
    )
    manifest = {
        "dependencies": {
            "renderer": {
                "version": "1.0",
                "command": [sys.executable, "prepare_dep.py"],
                "uses": ["prepare_dep.py"],
            },
            "validator": {
                "version": "1.0",
                "command": [sys.executable, "prepare_dep.py"],
                "uses": ["prepare_dep.py"],
            },
        },
        "pipelines": {
            "text": {
                "stages": [
                    {
                        "id": "plan",
                        "executor": "command",
                        "command": [sys.executable, "plan.py"],
                        "uses": ["plan.py"],
                        "needs": ["brief"],
                        "produces": {"scenes": {"path": "scenes.json"}},
                    },
                    {
                        "id": "scene",
                        "executor": "command",
                        "command": [sys.executable, "render_scene.py"],
                        "uses": ["render_scene.py"],
                        "dependencies": ["renderer"],
                        "foreach": {"artifact": "scenes", "format": "json"},
                        "gate": "scenes_gate",
                        "produces": {"rendered": {"path": "scene.txt"}},
                    },
                ]
            }
        },
        "checks": {
            "engine-match": {
                "artifact": "rendered",
                "command": [sys.executable, "check_engine.py"],
                "uses": ["check_engine.py"],
                "dependencies": ["validator"],
            }
        },
    }
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

    runner = CliRunner()
    start_video(tmp_path, runner)
    ticked = runner.invoke(main, ["tick", "rain"])
    assert ticked.exit_code == 0, ticked.output
    assert "Waiting for gate 'scenes_gate'" in ticked.output
    assert counter.read_text(encoding="utf-8").splitlines() == ["renderer:1.0", "validator:1.0"]

    shown = runner.invoke(main, ["gate", "show", "rain", "scenes_gate"])
    assert shown.exit_code == 0, shown.output
    revision = next(
        line.removeprefix("Revision: ").strip()
        for line in shown.output.splitlines()
        if line.startswith("Revision: ")
    )

    # Bump only the check's dependency: scene stays current, while approve re-runs the check with 2.0.
    manifest["dependencies"]["validator"]["version"] = "2.0"
    manifest["dependencies"]["unused"] = {"version": "1", "command": ["true"], "uses": ["missing"]}
    manifest["checks"]["notes"] = {
        "artifact": "rendered",
        "command": ["true"],
        "dependencies": ["unused"],
        "blocking": False,
    }
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    blocked_approve = runner.invoke(main, ["approve", "rain", "scenes_gate", revision])
    assert blocked_approve.exit_code == 1
    assert "engine-match did not pass" in blocked_approve.output
    assert counter.read_text(encoding="utf-8").splitlines() == [
        "renderer:1.0",
        "validator:1.0",
        "validator:2.0",
    ]

    # Now bump renderer to 2.0 too: scene becomes stale and reruns all items once on tick.
    del manifest["checks"]["notes"]
    del manifest["dependencies"]["unused"]
    manifest["dependencies"]["renderer"]["version"] = "2.0"
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    assert "scene: stale" in runner.invoke(main, ["status", "rain"]).output
    reticked = runner.invoke(main, ["tick", "rain"])
    assert reticked.exit_code == 0, reticked.output
    assert counter.read_text(encoding="utf-8").splitlines() == [
        "renderer:1.0",
        "validator:1.0",
        "validator:2.0",
        "renderer:2.0",
    ]


def test_dependency_timeout_and_missing_executable_clean_up_target(channel, tmp_path, monkeypatch):
    set_max_retries(channel, 0)
    pack = channel / "packs/demo"
    (pack / "hang.py").write_text(
        "import os, pathlib, time\n"
        "pathlib.Path(os.environ['REEL_DEPENDENCY_DIR'], 'temp.txt').write_text('x')\n"
        "time.sleep(5)\n",
        encoding="utf-8",
    )
    manifest = yaml.safe_load((pack / "pack.yaml").read_text(encoding="utf-8"))
    manifest["dependencies"] = {
        "slow": {"version": "1.0", "command": [sys.executable, "hang.py"], "uses": ["hang.py"]}
    }
    manifest["pipelines"]["text"]["stages"][0]["dependencies"] = ["slow"]
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

    monkeypatch.setattr(dependencies_module, "DEPENDENCY_TIMEOUT_SECONDS", 0.2)
    runner = CliRunner()
    start_video(tmp_path, runner)
    timed_out = runner.invoke(main, ["tick", "rain"])
    assert timed_out.exit_code == 1
    assert "timed out" in timed_out.output

    manifest["dependencies"]["slow"]["command"] = ["/nonexistent-reel-binary-xyz"]
    manifest["dependencies"]["slow"]["version"] = "1.1"
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    missing_bin = runner.invoke(main, ["tick", "rain"])
    assert missing_bin.exit_code == 1
    assert "could not start" in missing_bin.output
    assert "/nonexistent-reel-binary-xyz" in missing_bin.output
    assert "Cannot resolve executable" not in missing_bin.output


@pytest.mark.parametrize(
    ("env_name", "env_value"),
    [
        (CACHE_DIR_ENV, "   "),
        (CACHE_DIR_ENV, "bad\x07path"),
        (CACHE_DIR_ENV, "~reel-nonexistent-test-user-23/cache"),
        ("XDG_CACHE_HOME", "bad\npath"),
    ],
)
def test_invalid_cache_env_values_raise_prerequisite_error(tmp_path, monkeypatch, env_name, env_value):
    channel_dir = tmp_path / "channel"
    channel_dir.mkdir()
    monkeypatch.delenv(CACHE_DIR_ENV, raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv(env_name, env_value)
    with pytest.raises(StagePrerequisiteError, match="valid directory path"):
        resolve_cache_root(channel_dir)
