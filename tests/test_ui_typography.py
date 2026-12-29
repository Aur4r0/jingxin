"""界面字号与对比度的基础约束。"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _luminance(color):
    channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    low, high = sorted((_luminance(a), _luminance(b)))
    return (high + 0.05) / (low + 0.05)


class TypographyTests(unittest.TestCase):
    def setUp(self):
        self.theme = (ROOT / 'static/apple-studio.css').read_text(encoding='utf-8')

    def test_scale_minimum_is_13px(self):
        sizes = [int(v) for v in re.findall(r'--fs-[a-z]+:\s*(\d+)px', self.theme)]
        self.assertEqual(len(sizes), 6)
        self.assertGreaterEqual(min(sizes), 13)

    def test_no_hardcoded_small_text(self):
        files = [*ROOT.glob('static/*.css'), *ROOT.glob('static/*.js'), *ROOT.glob('templates/**/*.html')]
        for path in files:
            text = path.read_text(encoding='utf-8')
            for line in text.splitlines():
                if 'btn-close' in line:
                    continue
                for value in re.findall(r'font-size:\s*([\d.]+)px', line):
                    self.assertGreaterEqual(float(value), 13, f'{path.name}: {value}px')
                self.assertIsNone(re.search(r'font-size:\s*0?\.\d+rem', line), f'{path.name}: {line.strip()[:80]}')
            for value in re.findall(r"ctx\.font = '(\d+)px", text):
                self.assertGreaterEqual(int(value), 13, path.name)

    def test_theme_text_contrast(self):
        dark, light = self.theme.split('html[data-theme="light"] {', 1)
        for block in (dark, light.split('}', 1)[0]):
            tokens = dict(re.findall(r'--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})', block))
            for fg in ('text-0', 'text-1', 'text-2', 'accent', 'success', 'danger', 'warning'):
                for bg in ('bg-0', 'surface', 'surface-2'):
                    self.assertGreaterEqual(_contrast(tokens[fg], tokens[bg]), 4.5, f'{fg} on {bg}')
            for fill in ('accent-fill', 'accent-fill-hover', 'danger-fill', 'danger-fill-hover'):
                self.assertGreaterEqual(_contrast(tokens['on-accent'], tokens[fill]), 4.5, fill)


if __name__ == '__main__':
    unittest.main()
