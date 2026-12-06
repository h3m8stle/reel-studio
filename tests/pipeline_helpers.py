import yaml

from reel.cli import main


def set_max_retries(channel, max_retries):
    path = channel / "channel.yaml"
    settings = yaml.safe_load(path.read_text())
    settings["max_retries"] = max_retries
    path.write_text(yaml.safe_dump(settings))


def start_video(tmp_path, runner):
    brief = tmp_path / "idea.md"
    brief.write_text("Make a scene about rain.\n")
    created = runner.invoke(main, ["new", "rain", "--pipeline", "demo.text", "--brief", str(brief)])
    assert created.exit_code == 0, created.output


def declare_check(owner, filename, name, artifact, command, *, uses=(), blocking=True):
    manifest = owner / filename
    config = yaml.safe_load(manifest.read_text())
    config.setdefault("checks", {})[name] = {
        "artifact": artifact,
        "command": command,
        "uses": list(uses),
        "blocking": blocking,
    }
    manifest.write_text(yaml.safe_dump(config))
