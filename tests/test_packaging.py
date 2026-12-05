"""Checks of the packaging scripts that need no packaging tools."""
import os
import unittest

ISS = os.path.join(os.path.dirname(__file__), '..', 'packaging', 'windows', 'fnirsi_companion.iss')


class InnoScript(unittest.TestCase):
    def test_no_code_line_starts_with_a_hash(self):
        # Inno Setup's preprocessor reads every line whose first non-blank character is '#' as a directive, so a Pascal
        # character constant such as #13#10 at the start of a [Code] line stops the compile ("Unknown preprocessor
        # directive", CI run 47549468276).
        with open(ISS, encoding='utf-8-sig') as f:
            lines = f.read().splitlines()
        code = next(i for i, ln in enumerate(lines) if ln.strip().lower() == '[code]')
        bad = [(i + 1, ln) for i, ln in enumerate(lines) if i > code and ln.lstrip().startswith('#')]
        self.assertEqual(bad, [])


if __name__ == '__main__':
    unittest.main()
