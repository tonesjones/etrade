from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import daily_briefing
import etrade_auth
from etrade_auth import ET, update_env_tokens


class VerificationCodeTests(unittest.TestCase):
    def test_blank_code_asks_again_with_the_same_link(self):
        with (
            patch.dict(
                os.environ,
                {'ETRADE_CONSUMER_KEY': 'key', 'ETRADE_CONSUMER_SECRET': 'secret'},
                clear=True,
            ),
            patch.object(etrade_auth, 'load_dotenv'),
            patch.object(etrade_auth.webbrowser, 'open'),
            patch.object(etrade_auth.pyetrade, 'ETradeOAuth') as oauth_class,
            patch('builtins.input', side_effect=['', '  ', ' CODE1 ']) as prompt,
            patch('builtins.print'),
        ):
            oauth = oauth_class.return_value
            oauth.get_access_token.return_value = {
                'oauth_token': 'token',
                'oauth_token_secret': 'token-secret',
            }
            self.assertEqual(etrade_auth.main(['--no-write-env']), 0)
        self.assertEqual(prompt.call_count, 3)
        oauth.get_request_token.assert_called_once_with()
        oauth.get_access_token.assert_called_once_with('CODE1')


def check_refreshed_credentials(tmp_path):
    env_path = tmp_path / '.env'
    update_env_tokens(env_path, 'old-token', 'old-secret', auth_date='2026-10-21')
    launched = []

    def run(command):
        launched.append(Path(command[1]).name)
        if launched[-1] == 'etrade_auth.py':
            update_env_tokens(env_path, 'new-token', 'new-secret', auth_date='2026-10-22')
        else:
            assert os.environ['ETRADE_AUTH_DATE'] == '2026-10-22'
            assert os.environ['ETRADE_ACCESS_TOKEN'] == 'new-token'
            assert os.environ['ETRADE_ACCESS_TOKEN_SECRET'] == 'new-secret'
        return subprocess.CompletedProcess(command, 0)

    with (
        patch.dict(os.environ, {}, clear=True),
        patch.object(daily_briefing, 'ENV_PATH', env_path),
        patch.object(daily_briefing, 'datetime') as clock,
        patch.object(daily_briefing.subprocess, 'run', side_effect=run),
        patch('builtins.print'),
    ):
        clock.now.return_value = datetime(2026, 10, 22, 9, tzinfo=ET)
        assert daily_briefing.main([]) == 0
    assert launched == ['etrade_auth.py', 'build_briefing_prompt.py']


class DailyBriefingTests(unittest.TestCase):
    def test_build_inherits_refreshed_credentials_after_authorization(self):
        with tempfile.TemporaryDirectory() as directory:
            check_refreshed_credentials(Path(directory))

    def test_runs_builder_without_auth_when_current(self):
        with (
            patch.object(daily_briefing, 'authorization_needed', return_value=False),
            patch.object(daily_briefing.subprocess, 'run') as run,
            patch('builtins.print') as output,
        ):
            run.return_value.returncode = 0
            self.assertEqual(daily_briefing.main([]), 0)
        run.assert_called_once()
        self.assertTrue(str(run.call_args.args[0][1]).endswith('build_briefing_prompt.py'))
        self.assertIn('Duet', output.call_args.args[0])

    def test_auth_failure_stops_before_build(self):
        with (
            patch.object(daily_briefing, 'authorization_needed', return_value=True),
            patch.object(daily_briefing.subprocess, 'run') as run,
        ):
            run.return_value.returncode = 1
            self.assertEqual(daily_briefing.main([]), 1)
        run.assert_called_once()
        self.assertTrue(str(run.call_args.args[0][1]).endswith('etrade_auth.py'))

    def test_build_failure_is_returned_without_the_paste_hint(self):
        with (
            patch.object(daily_briefing, 'authorization_needed', return_value=False),
            patch.object(daily_briefing.subprocess, 'run') as run,
            patch('builtins.print') as output,
        ):
            run.return_value.returncode = 3
            self.assertEqual(daily_briefing.main([]), 3)
        run.assert_called_once()
        self.assertNotIn('Duet', ' '.join(str(c) for c in output.call_args_list))

    def test_instructions_skip_authorization_entirely(self):
        with (
            patch.object(daily_briefing, 'authorization_needed') as needed,
            patch.object(daily_briefing, 'load_dotenv') as dotenv,
            patch.object(daily_briefing.subprocess, 'run') as run,
            patch('builtins.print') as output,
        ):
            run.return_value.returncode = 0
            self.assertEqual(daily_briefing.main(['--instructions']), 0)
        needed.assert_not_called()
        dotenv.assert_not_called()
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertTrue(str(command[1]).endswith('build_briefing_prompt.py'))
        self.assertEqual(command[2:], ['--instructions'])
        self.assertIn('Duet', output.call_args.args[0])

    def test_instructions_failure_is_returned(self):
        with (
            patch.object(daily_briefing, 'authorization_needed') as needed,
            patch.object(daily_briefing.subprocess, 'run') as run,
            patch('builtins.print') as output,
        ):
            run.return_value.returncode = 4
            self.assertEqual(daily_briefing.main(['--instructions']), 4)
        needed.assert_not_called()
        self.assertNotIn('Duet', ' '.join(str(c) for c in output.call_args_list))

    def test_default_and_full_still_authorize_when_needed(self):
        for argv, extra in (([], []), (['--full'], ['--full'])):
            with self.subTest(argv=argv):
                with (
                    patch.object(daily_briefing, 'authorization_needed', return_value=True),
                    patch.object(daily_briefing, 'load_dotenv'),
                    patch.object(daily_briefing.subprocess, 'run') as run,
                    patch('builtins.print'),
                ):
                    run.return_value.returncode = 0
                    self.assertEqual(daily_briefing.main(argv), 0)
                names = [Path(call.args[0][1]).name for call in run.call_args_list]
                self.assertEqual(names, ['etrade_auth.py', 'build_briefing_prompt.py'])
                self.assertEqual(run.call_args_list[1].args[0][2:], extra)

    def test_default_skips_authorization_when_current(self):
        with (
            patch.object(daily_briefing, 'authorization_needed', return_value=False),
            patch.object(daily_briefing.subprocess, 'run') as run,
            patch('builtins.print'),
        ):
            run.return_value.returncode = 0
            self.assertEqual(daily_briefing.main(['--full']), 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][2:], ['--full'])

    def test_conflicting_flags_are_rejected(self):
        with patch('sys.stderr'), self.assertRaises(SystemExit):
            daily_briefing.main(['--instructions', '--full'])
