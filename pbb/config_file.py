"""测号配置默认使用 TOML，已有文件按扩展名保留格式。

**为什么单独一个模块**：界面和命令行都要写配置（「自动更新 start」、编辑器保存、
`main.py` 的自动更新 start），而 ``pbb/ui.py`` 会连带拉起 Tk —— 命令行里 import 它
既浪费又可能在没有显示环境时直接失败。默认读写使用 TOML，
两边共用同一套"保留原格式 + 原子替换"的写盘逻辑，避免两份实现漂移。
"""
import json
import os
from pathlib import Path
import tempfile


def _toml_parser():
    """Python 3.10 读写 TOML 都使用 tomli 校验。"""
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    return tomllib


def _legacy_yaml():
    """只有打开或更新旧文件时才需要额外的解析器。"""
    try:
        import yaml
    except ImportError as exc:
        raise ValueError('当前环境无法处理该旧格式，推荐使用 TOML 配置。') from exc
    return yaml


def load_config(path, base_dir=None) -> dict:
    """按扩展名读取配置，导入无扩展名文件时按 TOML 解析。

    ``base_dir`` 用于把相对路径解析到配置目录（界面里选中的往往只是一个裸文件名）；
    传 None 表示按当前工作目录解析。读完后统一走 ``flex.resolve_files``，把字符集
    文件里的相对路径按配置文件所在目录补全。
    """
    path = os.fspath(path)
    if base_dir is not None and not os.path.isabs(path):
        path = os.path.join(os.fspath(base_dir), path)
    suffix = os.path.splitext(path)[1].lower()
    if suffix in ('.toml', ''):
        with open(path, 'rb') as handle:
            cfg = _toml_parser().load(handle)
    else:
        with open(path, 'r', encoding='utf-8') as handle:
            if suffix == '.json':
                cfg = json.load(handle)
            elif suffix in ('.yaml', '.yml'):
                cfg = _legacy_yaml().safe_load(handle)
            else:
                raise ValueError('不支持该配置格式，推荐使用 .toml 文件。')
    from .flex import resolve_files
    return resolve_files(cfg, path)


def save_config(path, cfg) -> None:
    """保存配置到指定文件，保留该文件原有的格式。

    TOML 没有标准库写入器，这里手写最小序列化器：只支持配置里实际用到的标量、列表与
    单层内联表；遇到其它类型直接抛 ValueError。写盘前先 tomllib.loads 自校验一遍，并
    写入 .tmp 再替换，保证校验失败时原文件不被破坏（测号中途写 start 尤其需要这个）。
    """
    target = Path(path)
    suffix = target.suffix.lower()
    if suffix in ('.yaml', '.yml'):
        text = _legacy_yaml().safe_dump(cfg, allow_unicode=True, sort_keys=False)
    elif suffix == '.json':
        text = json.dumps(cfg, ensure_ascii=False, indent=2) + '\n'
    elif suffix in ('.toml', ''):
        def quoted(string):
            return json.dumps(string, ensure_ascii=False).replace('\x7f', r'\u007F')

        def value(item):
            if isinstance(item, bool):
                return 'true' if item else 'false'
            if isinstance(item, str):
                return quoted(item)
            if isinstance(item, (int, float)):
                return repr(item)
            if isinstance(item, list):
                return '[' + ', '.join(value(x) for x in item) + ']'
            if isinstance(item, dict):
                return '{' + ', '.join(quoted(k) + ' = ' + value(v)
                                       for k, v in item.items()) + '}'
            raise ValueError(f'TOML 无法保存 {type(item).__name__} 类型，请检查配置值。')
        text = '\n'.join(quoted(k) + ' = ' + value(v)
                         for k, v in cfg.items()) + '\n'
        _toml_parser().loads(text)  # 替换原文件前先验证序列化结果。
    else:
        raise ValueError('不支持该配置格式，推荐使用 .toml 文件。')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf8', dir=target.parent,
                                         prefix='.pbb-config-', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
