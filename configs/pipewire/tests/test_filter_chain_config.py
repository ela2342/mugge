"""Regression tests for production PW filter-chain convolver config (US-059).

Validates:
1. Config file structure and required properties
2. Convolver count and naming matches speaker pipeline
3. Node naming matches GraphManager expectations
4. Coefficient paths are correct
5. Anti-auto-routing properties are set
"""

import os
import unittest

CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir)
CONFIG_PATH = os.path.join(CONFIG_DIR, "30-filter-chain-convolver.conf")


class TestProductionFilterChainConfig(unittest.TestCase):
    """Test 30-filter-chain-convolver.conf structure."""

    def setUp(self):
        with open(CONFIG_PATH) as f:
            self.config = f.read()

    def test_config_exists(self):
        self.assertTrue(os.path.exists(CONFIG_PATH))

    def test_is_drop_in_fragment(self):
        """Production config must NOT include PW infrastructure modules."""
        self.assertNotIn("libpipewire-module-protocol-native", self.config)
        self.assertNotIn("libpipewire-module-client-node", self.config)
        self.assertNotIn("libpipewire-module-adapter", self.config)
        self.assertNotIn("libpipewire-module-rt", self.config)

    def test_has_filter_chain_module(self):
        self.assertIn("libpipewire-module-filter-chain", self.config)

    def test_has_eight_convolvers(self):
        """D-063: all 8 channels go through a convolver (HP/IEM = dirac)."""
        count = self.config.count("label  = convolver")
        self.assertEqual(count, 8, f"Expected 8 convolvers, found {count}")

    def test_convolver_names_match_speaker_pipeline(self):
        self.assertIn("conv_left_hp", self.config)
        self.assertIn("conv_right_hp", self.config)
        self.assertIn("conv_sub1_lp", self.config)
        self.assertIn("conv_sub2_lp", self.config)

    def test_eight_channel_io(self):
        """D-063: capture and playback are both 8ch (no bypass links)."""
        self.assertEqual(self.config.count("audio.channels"), 2)
        lines = [l.strip() for l in self.config.splitlines()
                 if "audio.channels" in l]
        for line in lines:
            self.assertTrue(line.endswith("= 8"), line)

    def test_coefficient_paths(self):
        """F-581: every filename points through the coefficient store's
        `current` link; nothing reads /etc/pi4audio/coeffs any more."""
        import re
        names = re.findall(r'filename\s*=\s*"([^"]+)"', self.config)
        self.assertEqual(len(names), 8)
        base = "/var/lib/mugge/coeffs/current/"
        self.assertEqual(names[:4], [base + n for n in (
            "combined_left_hp.wav", "combined_right_hp.wav",
            "combined_sub1_lp.wav", "combined_sub2_lp.wav")])
        self.assertEqual(names[4:], [base + "dirac.wav"] * 4)
        self.assertNotIn("/etc/pi4audio/coeffs", self.config)

    def test_no_template_placeholders(self):
        """Production config must not have template placeholders."""
        self.assertNotIn("@COEFF_DIR@", self.config)
        self.assertNotIn("@", self.config)

    def test_node_names_for_graph_manager(self):
        self.assertIn('node.name', self.config)
        self.assertIn('"pi4audio-convolver"', self.config)
        self.assertIn('"pi4audio-convolver-out"', self.config)

    def test_auto_connect_disabled(self):
        """Both nodes must disable auto-connect to prevent session manager interference."""
        count = self.config.count("node.autoconnect")
        self.assertGreaterEqual(count, 2,
                                "Both capture and playback need node.autoconnect")

    def test_playback_not_passive(self):
        """F-587: the convolver output must run without a meter pulling on it."""
        import re
        self.assertIsNone(re.search(r"^\s*node\.passive\s*=", self.config, re.M))

    def test_no_suspend_on_idle(self):
        count = self.config.count("session.suspend-timeout-seconds")
        self.assertGreaterEqual(count, 2)
        count = self.config.count("node.pause-on-idle")
        self.assertGreaterEqual(count, 2)

    def test_aux_channel_positions(self):
        """Channels should use AUX positions, not FL/FR/RL/RR."""
        self.assertIn("AUX0", self.config)
        self.assertIn("AUX1", self.config)
        self.assertIn("AUX2", self.config)
        self.assertIn("AUX3", self.config)

    def test_no_gain_nodes(self):
        """Filter-chain must not use gain/volume/bq_lowshelf builtin labels.

        PW 1.4.9's convolver silently ignores config.gain (Finding 4, GM-12).
        Attenuation is instead applied via 'linear' builtin nodes chained after
        each convolver: y = x * Mult + 0.0 (flat gain).  These are permitted
        because they are attenuation-only (Mult <= 1.0) and documented in the
        config header.  Standalone gain/volume nodes and biquad shelving are
        still banned -- they would bypass the safety-reviewed gain staging."""
        lower = self.config.lower()
        self.assertNotIn("label = gain", lower)
        self.assertNotIn("label  = gain", lower)
        self.assertNotIn("label = volume", lower)
        self.assertNotIn("label  = volume", lower)
        self.assertNotIn("bq_lowshelf", lower)

    def test_linear_gain_nodes_exist(self):
        """Config must have exactly 8 linear builtin nodes (PW 1.4.9 workaround).

        Each convolver output is chained through a linear node for persistent
        attenuation: conv_X:Out -> gain_X:In.  The linear builtin computes
        y = x * Mult + Add.  Mult must be <= 1.0 (attenuation only, D-009)
        and Add must be 0.0 (no DC offset)."""
        import re

        # Count linear nodes.
        linear_count = len(re.findall(r'label\s*=\s*linear', self.config))
        self.assertEqual(linear_count, 8,
                         f"Expected 8 linear gain nodes, found {linear_count}")

        # Verify each linear node has Mult <= 1.0 (attenuation only).
        mult_values = re.findall(r'"Mult"\s*=\s*([\d.]+)', self.config)
        self.assertEqual(len(mult_values), 8,
                         f"Expected 8 Mult values, found {len(mult_values)}")
        for val_str in mult_values:
            # D-063 universal audio gate: every gain boots at exactly 0.0.
            self.assertEqual(float(val_str), 0.0,
                             f"D-063: boot Mult must be 0.0, got {val_str}")

        # Verify Add = 0.0 on all linear nodes (no DC offset).
        add_values = re.findall(r'"Add"\s*=\s*([\d.]+)', self.config)
        self.assertEqual(len(add_values), 8,
                         f"Expected 8 Add values, found {len(add_values)}")
        for val_str in add_values:
            self.assertEqual(float(val_str), 0.0,
                             f"Add must be 0.0, got {val_str}")

    def test_linear_nodes_chained_after_convolvers(self):
        """Each speaker convolver output chains through its delay (F-348 C5)
        into its linear node: conv -> delay -> gain."""
        import re
        links = set(re.findall(r'\{\s*output\s*=\s*"([^"]+)"\s+input\s*=\s*"([^"]+)"\s*\}', self.config))
        for ch in ("left_hp", "right_hp", "sub1_lp", "sub2_lp"):
            self.assertIn((f"conv_{ch}:Out", f"delay_{ch}:In"), links)
            self.assertIn((f"delay_{ch}:Out", f"gain_{ch}:In"), links)
            self.assertNotIn((f"conv_{ch}:Out", f"gain_{ch}:In"), links)

    def test_delay_nodes_boot_at_0_seconds_and_pinned(self):
        """F-348 C5 (AE 2e316366): builtin delay, max-delay 0.05 s, boot
        "Delay (s)" 0, Feedback/Feedforward 0."""
        import re
        for ch in ("left_hp", "right_hp", "sub1_lp", "sub2_lp"):
            m = re.search(r"name\s*=\s*delay_%s\s+label\s*=\s*delay\s+config\s*=\s*\{([^}]*)\}"
                          r"\s+control\s*=\s*\{([^}]*)\}" % ch, self.config)
            self.assertIsNotNone(m, ch)
            self.assertIn('"max-delay" = 0.05', m.group(1))
            self.assertEqual(m.group(2).split(), ['"Delay', '(s)"', "=", "0", '"Feedback"', "=", "0",
                                                  '"Feedforward"', "=", "0"])

    def test_outputs_after_the_limiters(self):
        """Limiter r4: speaker outputs come from the backstop clamps after
        the limiters (gain -> limiter -> clamp); F-632 (AE 6cebac8e): HP/IEM
        from their +-1.0 backstop clamps after the gains."""
        import re
        block = re.search(r"outputs\s*=\s*\[(.*?)\]", self.config, re.S).group(1)
        outs = re.findall(r'"([^"]+)"', block)
        self.assertEqual(outs, [
            "clamp_left_hp:Out", "clamp_right_hp:Out", "clamp_sub1_lp:Out", "clamp_sub2_lp:Out",
            "clamp_hp_l:Out", "clamp_hp_r:Out", "clamp_iem_l:Out", "clamp_iem_r:Out"])

    def test_capture_is_audio_sink(self):
        self.assertIn("Audio/Sink", self.config)

    def test_no_hardcoded_context_properties(self):
        """Drop-in fragment should not override global context.properties."""
        self.assertNotIn("context.properties", self.config)
        self.assertNotIn("context.spa-libs", self.config)


if __name__ == "__main__":
    unittest.main()
