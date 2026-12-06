import ast
import inspect
from pathlib import Path

import pytest
import yaml

from reel import pipeline
from reel.channel import ReelError
from reel.pipeline import ChannelSettings, ItemsLoader, UniqueKeysLoader, load_items_yaml

SAFE_YAML_LOADERS = frozenset(
    {"SafeLoader", "CSafeLoader", "BaseLoader", "CBaseLoader", "ItemsLoader", "UniqueKeysLoader"}
)
UNSAFE_YAML_FUNCS = frozenset({"unsafe_load", "unsafe_load_all", "full_load", "full_load_all", "load_all"})


@pytest.mark.parametrize("loader", [UniqueKeysLoader, ItemsLoader])
def test_custom_loaders_subclass_safe_loader(loader):
    assert issubclass(loader, yaml.SafeLoader)


def test_items_loader_rejects_unsafe_yaml_tags():
    with pytest.raises(yaml.constructor.ConstructorError, match="could not determine a constructor"):
        load_items_yaml('- {id: scene, data: {text: !!python/object/apply:builtins.eval ["1 + 1"]}}')


def test_config_read_rejects_unsafe_yaml_tags(tmp_path):
    config_file = tmp_path / "channel.yaml"
    config_file.write_text('max_retries: !!python/object/apply:builtins.eval ["1 + 1"]\n', encoding="utf-8")

    with pytest.raises(ReelError, match="Invalid configuration"):
        ChannelSettings.read(config_file)


def test_pipeline_module_uses_only_safe_yaml_loaders():
    source_path = Path(inspect.getsourcefile(pipeline) or "")
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "yaml":
            imported = {alias.name for alias in node.names}
            forbidden = imported & (UNSAFE_YAML_FUNCS | {"load"})
            assert not forbidden, f"Forbidden direct YAML load import in reel.pipeline: {sorted(forbidden)}"

    yaml_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "yaml"
    ]
    load_calls = [
        call for call in yaml_calls if isinstance(call.func, ast.Attribute) and call.func.attr == "load"
    ]
    unsafe_calls = [
        call.func.attr
        for call in yaml_calls
        if isinstance(call.func, ast.Attribute) and call.func.attr in UNSAFE_YAML_FUNCS
    ]
    assert not unsafe_calls, f"Unsafe YAML load calls in reel.pipeline: {unsafe_calls}"
    assert load_calls, "Expected yaml.load in reel.pipeline"

    for call in load_calls:
        loader_kw = next((kw.value for kw in call.keywords if kw.arg == "Loader"), None)
        assert loader_kw is not None, "yaml.load call must pass an explicit Loader"
        if isinstance(loader_kw, ast.Name):
            loader_name = loader_kw.id
        elif isinstance(loader_kw, ast.Attribute):
            loader_name = loader_kw.attr
        else:
            loader_name = ""
        assert loader_name in SAFE_YAML_LOADERS, f"Unsafe YAML loader in reel.pipeline: {loader_name!r}"
