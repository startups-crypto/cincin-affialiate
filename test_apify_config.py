import os
import unittest
from unittest.mock import patch
from settings import apify_access

class ApifyConfigTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{},clear=True);self.env.start();self.addCleanup(self.env.stop)
    def test_legacy_config_remains_disabled(self):self.assertEqual(apify_access({}),(False,''))
    def test_toml_token_implies_enabled_if_flag_missing(self):
        self.assertEqual(apify_access({'apify':{'api_token':' token '}}),(True,'token'))
    def test_explicit_toml_disable_respected(self):
        self.assertEqual(apify_access({'apify':{'api_token':'token','enabled':False}}),(False,'token'))
    def test_railway_variables_override_old_toml(self):
        with patch.dict(os.environ,{'APIFY_API_TOKEN':' env-token '}):
            self.assertEqual(apify_access({'apify':{'api_token':'old','enabled':False}}),(True,'env-token'))
    def test_env_disable_works(self):
        with patch.dict(os.environ,{'APIFY_API_TOKEN':'token','APIFY_ENABLED':'false'}):
            self.assertEqual(apify_access({}),(False,'token'))
    def test_invalid_flag_does_not_echo_secrets(self):
        with patch.dict(os.environ,{'APIFY_ENABLED':'bad-secret-value'}):
            with self.assertRaises(ValueError) as caught:apify_access({})
            self.assertNotIn('bad-secret-value',str(caught.exception))
    def test_alias_supported(self):
        with patch.dict(os.environ,{'APIFY_TOKEN':'token'}):self.assertEqual(apify_access({}),(True,'token'))
    def test_string_false_is_parsed_safely(self):
        self.assertEqual(apify_access({'apify':{'enabled':'false'}}),(False,''))
    def test_railway_quoted_flag_is_accepted(self):
        with patch.dict(os.environ,{'APIFY_ENABLED':'\"true\"','APIFY_API_TOKEN':'token'}):
            self.assertEqual(apify_access({}),(True,'token'))

    def test_parse_error_reports_location_not_secret(self):
        from settings import load_settings
        with patch.dict(os.environ,{'CONFIG_TOML':'[telegram]\ntoken = BAD_SECRET_VALUE\n'}):
            with self.assertRaises(ValueError) as caught:load_settings()
            self.assertIn('Строка 2',str(caught.exception))
            self.assertNotIn('BAD_SECRET_VALUE',str(caught.exception))
    def test_env_flag_error_names_field(self):
        from settings import load_settings
        with patch.dict(os.environ,{'CONFIG_TOML':'[telegram]','APIFY_ENABLED':'bad'}):
            with self.assertRaises(ValueError) as caught:load_settings()
            self.assertIn('APIFY_ENABLED',str(caught.exception))
