"""前缀顺序（enumeration.prefix_order）与随机逐前缀模式的回归测试。

验证：
  * mode 1 恒为 sequential；mode 2/3/4 支持 random（打乱前缀）与 sequential（按顺序逐前缀）；
  * 旧配置（mode 2/3/4 带 prefix_ranges 但未写 prefix_order）兼容视为 sequential；
  * prefix_order="sequential" 复用全局 ranges[0] 总控制器并支持自动更新 start；
  * 随机模式下显式 end 表示抽样次数，不截断到完整字符集空间；
  * UI 编辑器按前缀顺序启用/禁用单前缀区间，并正确保留/清理 prefix_ranges。
"""
import copy
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pbb import autostart, sequential, ui                 # noqa: E402
from pbb.main import (ConfigError, _build_task_config,    # noqa: E402
                      _config_warnings, _validate_config)


def make_config(mode=2, **enumeration):
    en = {
        'mode': mode,
        'variable_length': 3,
        'ranges': [{'start': 0, 'end': -1}],
    }
    en.update(enumeration)
    return {
        'team_name': 'Shabby_fish',
        'prefixes': [{'name': 'A#'}, {'name': 'B#'}, {'name': 'C#'}],
        'suffixes': [{'name': '+'}],
        'character_set': {'single_char_length': 1, 'types': [1]},  # 10 chars, full_total = 1000
        'enumeration': en,
        'collection': {'min_qp': 5000, 'score_list': 'qp'},
        'output': {'output_xp': 0, 'log_output': 1, 'speed_output': 1, 'result_file': 'r.txt'},
        'threads': {'worker_threads': -1},
    }


class PrefixOrderSemanticsTests(unittest.TestCase):
    def test_prefix_order_resolution_and_legacy_compat(self):
        self.assertEqual(sequential.prefix_order(make_config(mode=1)), 'sequential')
        self.assertEqual(sequential.prefix_order(make_config(mode=2)), 'random')
        self.assertEqual(sequential.prefix_order(make_config(mode=3)), 'random')
        self.assertEqual(sequential.prefix_order(make_config(mode=4)), 'random')
        self.assertEqual(
            sequential.prefix_order(make_config(mode=2, prefix_order='sequential')),
            'sequential',
        )
        self.assertEqual(
            sequential.prefix_order(make_config(mode=2, prefix_order='random')),
            'random',
        )
        legacy = make_config(
            mode=2,
            prefix_ranges=[{'count': 1, 'start': 0, 'end': 300},
                           {'count': 2, 'start': 0, 'end': 500}],
        )
        self.assertEqual(sequential.prefix_order(legacy), 'sequential')
        self.assertTrue(sequential.is_prefix_sequential(legacy))

    def test_validation_rejects_contradictory_or_invalid_prefix_order(self):
        bad_cases = [
            make_config(mode=2, prefix_order='shuffle'),
            make_config(mode=1, prefix_order='random'),
            make_config(
                mode=2,
                prefix_order='random',
                prefix_ranges=[{'count': 3, 'start': 0, 'end': 100}],
            ),
        ]
        for cfg in bad_cases:
            with self.subTest(en=cfg['enumeration']):
                with self.assertRaises(ConfigError):
                    _validate_config(cfg)

        ok_cases = [
            make_config(mode=1, prefix_order='sequential'),
            make_config(mode=2, prefix_order='sequential'),
            make_config(
                mode=2,
                prefix_order='sequential',
                prefix_ranges=[{'count': 3, 'start': 0, 'end': 2500}],
            ),
            make_config(
                mode=3,
                prefix_ranges=[{'count': 1, 'start': 0, 'end': 100},
                               {'count': 2, 'start': 0, 'end': 200}],
            ),
        ]
        for cfg in ok_cases:
            with self.subTest(en=cfg['enumeration']):
                _validate_config(cfg)

    def test_random_with_prefix_ranges_emits_no_warning(self):
        cfg = make_config(
            mode=2,
            prefix_ranges=[{'count': 1, 'start': 0, 'end': 300},
                           {'count': 2, 'start': 0, 'end': 500}],
        )
        _validate_config(cfg)
        self.assertEqual(_config_warnings(cfg), [])

    def test_task_mapping_uses_global_window_and_does_not_clamp_random_budget(self):
        # 单前缀完整空间 = 10^3 = 1000，随机模式下显式 end=2500 不应被夹回 1000。
        cfg = make_config(
            mode=2,
            prefix_order='sequential',
            ranges=[{'start': 2600, 'end': 6000}],
            prefix_ranges=[{'count': 1, 'start': 0, 'end': 2500},
                           {'count': 1, 'start': 0, 'end': 1500},
                           {'count': 1, 'start': 0, 'end': 3000}],
        )
        before = copy.deepcopy(cfg)
        _validate_config(cfg)
        self.assertEqual(sequential.totals(cfg), [2500, 1500, 3000])
        self.assertEqual(sequential.global_bounds(cfg), (2600, 6000))
        task = _build_task_config(cfg)
        self.assertEqual(task['prefix_range_L'], '0,100,0')
        self.assertEqual(task['prefix_range_R'], '0,1500,2000')
        self.assertEqual(cfg, before)

        # 随机打乱前缀模式下不传 prefix_range_L/R。
        shuffled = make_config(mode=2, prefix_order='random', ranges=[{'start': 10, 'end': 500}])
        task_shuffled = _build_task_config(shuffled)
        self.assertNotIn('prefix_range_L', task_shuffled)
        self.assertNotIn('prefix_range_R', task_shuffled)

        # mode=2 + prefix_order=sequential 且无 prefix_ranges 时按各前缀完整空间顺序展开。
        seq_default = make_config(mode=2, prefix_order='sequential', ranges=[{'start': 1200, 'end': -1}])
        task_default = _build_task_config(seq_default)
        self.assertEqual(task_default['prefix_range_L'], '0,200,0')
        self.assertEqual(task_default['prefix_range_R'], '0,1000,1000')

        # mode=1 仍需将显式 end 夹到完整空间，避免顺序编号回绕。
        seq_m1 = make_config(
            mode=1,
            prefix_ranges=[{'count': 3, 'start': 0, 'end': 2500}],
        )
        self.assertEqual(sequential.totals(seq_m1), [1000, 1000, 1000])

    def test_start_updater_and_ui_advance_global_start_for_sequential_random(self):
        cfg = make_config(
            mode=2,
            prefix_order='sequential',
            ranges=[{'start': 0, 'end': -1}],
            prefix_ranges=[{'count': 1, 'start': 0, 'end': 300},
                           {'count': 2, 'start': 0, 'end': 400}],
        )
        layout = copy.deepcopy(cfg['enumeration']['prefix_ranges'])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'c.toml'
            ui.save_config(path, cfg)
            updater = autostart.StartUpdater(path, cfg)
            self.assertEqual(updater.end, 1100)
            updater.finish(500)
            saved = ui.load_config(str(path))
            self.assertEqual(saved['enumeration']['ranges'][0]['start'], 500)
            self.assertEqual(saved['enumeration']['prefix_ranges'], layout)

            # UI _advance_config_start 同样应推进并按总配额夹紧。
            ui.save_config(path, cfg)
            owner = types.SimpleNamespace(
                _run_start_updated=False, _run_origin=cfg, _run_config_path=str(path),
                _run_result_file=None, _run_processed=5000, _run_effective_start=0,
                _run_last_saved_config=copy.deepcopy(cfg),
                auto_start_var=types.SimpleNamespace(get=lambda: True),
                status_var=Mock(),
            )
            ui.Monitor._advance_config_start(owner)
            saved_ui = ui.load_config(str(path))
            self.assertEqual(saved_ui['enumeration']['ranges'][0]['start'], 1100)
            self.assertEqual(saved_ui['enumeration']['prefix_ranges'], layout)

    def test_hp_characters_toml_maps_cleanly_when_present(self):
        hp_path = Path(r'D:\namerena\pbb-7.1.0\config\hp_characters.toml')
        if not hp_path.exists():
            self.skipTest('hp_characters.toml not present on this machine')
        cfg = ui.load_config(str(hp_path))
        _validate_config(cfg)
        self.assertEqual(_config_warnings(cfg), [])
        self.assertEqual(sequential.prefix_order(cfg), 'sequential')
        self.assertEqual(sequential.global_bounds(cfg), (0, 538_000_000_000_000))
        cfg['enumeration']['ranges'][0]['start'] = 3_500_000_000_000
        task = _build_task_config(cfg)
        left = [int(x) for x in task['prefix_range_L'].split(',')]
        right = [int(x) for x in task['prefix_range_R'].split(',')]
        self.assertEqual((left[0], right[0]), (0, 0))
        self.assertEqual((left[1], right[1]), (0, 5_000_000_000_000))


class PrefixOrderEditorTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        self.temp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp.name) / 'cfg.toml'
        self.cfg = make_config(
            mode=2,
            prefix_order='sequential',
            prefix_ranges=[{'count': 1, 'start': 0, 'end': 300},
                           {'count': 1, 'start': 0, 'end': 500},
                           {'count': 1, 'start': 0, 'end': 700}],
        )
        ui.save_config(self.config_path, self.cfg)
        tk_init, top_init = tk.Tk.__init__, tk.Toplevel.__init__

        def hidden_tk(window, *args, **kwargs):
            tk_init(window, *args, **kwargs)
            window.withdraw()

        def hidden_top(window, *args, **kwargs):
            top_init(window, *args, **kwargs)
            window.withdraw()

        with patch.object(ui, 'load_ui_font'), \
             patch.object(ui, 'configure_windows_identity'), \
             patch.object(ui, 'apply_windows_window_icon'), \
             patch.object(tk.Tk, '__init__', hidden_tk), \
             patch.object(tk.Toplevel, '__init__', hidden_top), \
             patch.object(ui, 'CONFIG_DIR', self.temp.name), \
             patch.object(ui.messagebox, 'showerror', side_effect=AssertionError):
            self.app = ui.Monitor()
            self.app._set_config_path(str(self.config_path))
            self.app._open_editor()
            self.app.update_idletasks()

    def tearDown(self):
        try:
            self.app._cancel_scheduled_after()
            self.app._close_editor()
        finally:
            self.app.destroy()
            self.temp.cleanup()

    def test_editor_toggles_prefix_range_widgets_and_persists_choice(self):
        # 初始为 mode=2 + prefix_order=sequential：可编辑单前缀区间，保留 prefix_ranges。
        self.assertFalse(self.app.prefix_rows[0]['range_widgets'][0].instate(['disabled']))
        self.assertFalse(self.app.prefix_order_widgets[0].instate(['disabled']))
        saved_seq = self.app._editor_config()
        self.assertEqual(saved_seq['enumeration']['prefix_order'], 'sequential')
        self.assertEqual(
            saved_seq['enumeration']['prefix_ranges'],
            [{'count': 1, 'start': 0, 'end': 300},
             {'count': 1, 'start': 0, 'end': 500},
             {'count': 1, 'start': 0, 'end': 700}],
        )

        # 切换到「打乱前缀」：禁掉单前缀区间，保存时移除 prefix_ranges。
        self.app.editor_vars['enumeration.prefix_order'].set('打乱前缀')
        self.app._refresh_prefix_range_state()
        self.assertTrue(self.app.prefix_rows[0]['range_widgets'][0].instate(['disabled']))
        saved_rand = self.app._editor_config()
        self.assertEqual(saved_rand['enumeration']['prefix_order'], 'random')
        self.assertNotIn('prefix_ranges', saved_rand['enumeration'])

        # 切换到「顺序枚举」：前缀顺序强制为「按顺序逐前缀」且不可改，保存时省略 prefix_order。
        self.app.editor_vars['enumeration.mode'].set('顺序枚举')
        self.app._refresh_prefix_range_state()
        self.assertEqual(self.app.editor_vars['enumeration.prefix_order'].get(), '按顺序逐前缀')
        self.assertTrue(self.app.prefix_order_widgets[0].instate(['disabled']))
        self.assertFalse(self.app.prefix_rows[0]['range_widgets'][0].instate(['disabled']))
        saved_m1 = self.app._editor_config()
        self.assertEqual(saved_m1['enumeration']['mode'], 1)
        self.assertNotIn('prefix_order', saved_m1['enumeration'])
        self.assertEqual(len(saved_m1['enumeration']['prefix_ranges']), 3)


if __name__ == '__main__':
    unittest.main()
