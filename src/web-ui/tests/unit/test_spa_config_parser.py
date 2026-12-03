"""Tests for SPA config parser and filter-chain topology extraction."""

import pathlib

import pytest

from app.spa_config_parser import (
    extract_filter_chain_topology,
    parse_spa_config,
)

# Path to the real config file used as fixture
CONFIG_PATH = pathlib.Path(__file__).resolve().parents[4] / "configs/pipewire/30-filter-chain-convolver.conf"


@pytest.fixture
def config_text():
    return CONFIG_PATH.read_text()


@pytest.fixture
def parsed(config_text):
    return parse_spa_config(config_text)


@pytest.fixture
def topology(parsed):
    return extract_filter_chain_topology(parsed)


# ── Parsing basics ──────────────────────────────────────────────


class TestParseSpaConfig:
    def test_returns_dict(self, parsed):
        assert isinstance(parsed, dict)

    def test_context_modules_is_list(self, parsed):
        assert "context.modules" in parsed
        assert isinstance(parsed["context.modules"], list)
        assert len(parsed["context.modules"]) == 1

    def test_module_name(self, parsed):
        module = parsed["context.modules"][0]
        assert module["name"] == "libpipewire-module-filter-chain"

    def test_node_description(self, parsed):
        args = parsed["context.modules"][0]["args"]
        assert args["node.description"] == "FIR Convolver (8ch x 16k taps)"

    def test_filter_graph_exists(self, parsed):
        args = parsed["context.modules"][0]["args"]
        assert "filter.graph" in args
        graph = args["filter.graph"]
        assert "nodes" in graph
        assert "links" in graph
        assert "inputs" in graph
        assert "outputs" in graph

    def test_capture_props(self, parsed):
        args = parsed["context.modules"][0]["args"]
        cap = args["capture.props"]
        assert cap["node.name"] == "pi4audio-convolver"
        assert cap["media.class"] == "Audio/Sink"
        assert cap["audio.channels"] == 8
        assert cap["node.autoconnect"] is False

    def test_audio_position_array(self, parsed):
        args = parsed["context.modules"][0]["args"]
        pos = args["capture.props"]["audio.position"]
        assert pos == ["AUX0", "AUX1", "AUX2", "AUX3", "AUX4", "AUX5", "AUX6", "AUX7"]

    def test_playback_props(self, parsed):
        args = parsed["context.modules"][0]["args"]
        play = args["playback.props"]
        assert play["node.name"] == "pi4audio-convolver-out"
        assert "node.passive" not in play  # F-587: the output is not passive


# ── Topology extraction ────────────────────────────────────────


class TestExtractTopology:
    def test_node_count(self, topology):
        # D-063: 8 convolver + 8 gain; limiter r4: + 3 limiters (mains stereo,
        # sub1, sub2) + 4 backstop clamps; F-348 C5: + 4 speaker delays;
        # F-632 (AE 6cebac8e): + 4 HP/IEM backstop clamps; F-632 (AE r2
        # 89904a37): + 4 speaker NaN scrubs; F-642 (AE 46edc602): + 8 input
        # scrubs = 43
        assert len(topology["nodes"]) == 43

    def test_clamp_nodes(self, topology):
        """Limiter r2/r4: the speaker clamps are backstops AFTER the limiters,
        at the channel ceiling + 0.5 dB (never the old +-1.0). F-632 (AE
        6cebac8e): the HP/IEM clamps after the gains are +-1.0 (NaN -> 0, not
        a level limit)."""
        clamps = [n for n in topology["nodes"] if n["label"] == "clamp"]
        assert {n["name"] for n in clamps} == {
            "clamp_left_hp", "clamp_right_hp", "clamp_sub1_lp", "clamp_sub2_lp",
            "clamp_hp_l", "clamp_hp_r", "clamp_iem_l", "clamp_iem_r",
            "scrub_left_hp", "scrub_right_hp", "scrub_sub1_lp", "scrub_sub2_lp"} | {
            f"scrub_in_{c}" for c in ("left_hp", "right_hp", "sub1_lp", "sub2_lp",
                                      "hp_l", "hp_r", "iem_l", "iem_r")}
        for n in clamps:
            if n["name"] in ("clamp_hp_l", "clamp_hp_r", "clamp_iem_l", "clamp_iem_r"):
                assert n["control"]["Min"] == -1.0 and n["control"]["Max"] == 1.0
                continue
            if n["name"].startswith("scrub_"):   # F-642: wide, +-100 (= the clamp's control range)
                assert n["control"]["Min"] == -100.0 and n["control"]["Max"] == 100.0
                continue
            # Owner rule #99: sub 2 has no speaker in the boot profile: silent (0).
            if n["name"] == "clamp_sub2_lp":
                assert n["control"]["Max"] == 0.0
            else:
                assert 0.0 < n["control"]["Max"] < 1.0
            assert n["control"]["Min"] == -n["control"]["Max"]

    def test_limiter_nodes(self, topology):
        lims = {n["name"]: n for n in topology["nodes"] if n["type"] == "lv2"}
        assert set(lims) == {"limiter_mains", "limiter_sub1", "limiter_sub2"}
        assert lims["limiter_mains"]["plugin"].endswith("/limiter_stereo")
        assert lims["limiter_sub1"]["plugin"].endswith("/limiter_mono")

    def test_convolver_nodes(self, topology):
        convolvers = [n for n in topology["nodes"] if n["label"] == "convolver"]
        assert len(convolvers) == 8
        names = {n["name"] for n in convolvers}
        assert names == {
            "conv_left_hp", "conv_right_hp", "conv_sub1_lp", "conv_sub2_lp",
            "conv_hp_l", "conv_hp_r", "conv_iem_l", "conv_iem_r",
        }

    def test_gain_nodes(self, topology):
        gains = [n for n in topology["nodes"] if n["label"] == "linear"]
        assert len(gains) == 8
        names = {n["name"] for n in gains}
        assert names == {
            "gain_left_hp", "gain_right_hp", "gain_sub1_lp", "gain_sub2_lp",
            "gain_hp_l", "gain_hp_r", "gain_iem_l", "gain_iem_r",
        }

    def test_all_nodes_are_builtin_or_the_limiters(self, topology):
        for node in topology["nodes"]:
            assert node["type"] == "builtin" or node["name"].startswith("limiter_")

    def test_convolver_has_config(self, topology):
        conv = next(n for n in topology["nodes"] if n["name"] == "conv_left_hp")
        assert "config" in conv
        assert conv["config"]["filename"] == "/var/lib/mugge/coeffs/current/combined_left_hp.wav"  # F-581

    def test_gain_has_control(self, topology):
        # D-063: universal audio gate — all Mult defaults to 0.0 (muted at startup).
        gain = next(n for n in topology["nodes"] if n["name"] == "gain_left_hp")
        assert "control" in gain
        assert gain["control"]["Mult"] == 0.0
        assert gain["control"]["Add"] == 0.0

    def test_sub_gain_values(self, topology):
        # D-063: all gains start at 0.0 (muted). Runtime pw-cli sets operational values.
        gain = next(n for n in topology["nodes"] if n["name"] == "gain_sub1_lp")
        assert gain["control"]["Mult"] == 0.0

    def test_link_count(self, topology):
        # 4 speaker channels conv -> delay -> gain -> limiter -> clamp (4
        # links each, F-348 C5) + 4 HP/IEM conv -> gain -> clamp (2 links
        # each, F-632) + 4 speaker gain -> scrub -> limiter (one more link each,
        # F-632 AE r2) + 8 input scrub -> conv (F-642) = 36
        assert len(topology["links"]) == 36

    def test_link_pairing(self, topology):
        pairs = {(l["output_node"], l["input_node"]) for l in topology["links"]}
        lim = {"left_hp": "limiter_mains", "right_hp": "limiter_mains",
               "sub1_lp": "limiter_sub1", "sub2_lp": "limiter_sub2"}
        for ch, l in lim.items():
            assert (f"conv_{ch}", f"delay_{ch}") in pairs
            assert (f"delay_{ch}", f"gain_{ch}") in pairs
            assert (f"conv_{ch}", f"gain_{ch}") not in pairs
            # F-632 (AE r2): gain -> scrub -> limiter; the limiter sees no gain directly
            assert (f"gain_{ch}", f"scrub_{ch}") in pairs
            assert (f"scrub_{ch}", l) in pairs
            assert (f"gain_{ch}", l) not in pairs
            assert (l, f"clamp_{ch}") in pairs
        for ch in lim:   # the limiter is the last level-changing stage: nothing bypasses it
            into_clamp = [o for o, i in pairs if i == f"clamp_{ch}"]
            assert into_clamp == [lim[ch]], (ch, into_clamp)
        assert ("conv_hp_l", "gain_hp_l") in pairs
        assert ("conv_hp_r", "gain_hp_r") in pairs
        assert ("conv_iem_l", "gain_iem_l") in pairs
        assert ("conv_iem_r", "gain_iem_r") in pairs

    def test_input_count(self, topology):
        # D-063: 8 convolver inputs
        assert len(topology["inputs"]) == 8

    def test_inputs_are_convolver_inputs(self, topology):
        """F-642: every input is an input scrub that feeds its convolver."""
        pairs = {(l["output_node"], l["input_node"]) for l in topology["links"]}
        for inp in topology["inputs"]:
            assert inp["node"].startswith("scrub_in_")
            assert inp["port"] == "In"
            assert (inp["node"], "conv_" + inp["node"][len("scrub_in_"):]) in pairs

    def test_output_count(self, topology):
        # D-063: 8 gain outputs
        assert len(topology["outputs"]) == 8

    def test_outputs(self, topology):
        """Every channel leaves through its backstop clamp (F-632: HP/IEM too)."""
        names = [o["node"] for o in topology["outputs"]]
        assert names[:4] == ["clamp_left_hp", "clamp_right_hp", "clamp_sub1_lp", "clamp_sub2_lp"]
        assert names[4:] == ["clamp_hp_l", "clamp_hp_r", "clamp_iem_l", "clamp_iem_r"]
        assert all(o["port"] == "Out" for o in topology["outputs"])


# ── Edge cases ─────────────────────────────────────────────────


class TestEdgeCases:
    def test_comments_ignored(self):
        text = """
        # This is a comment
        key1 = "value1"
        # Another comment
        key2 = 42
        """
        result = parse_spa_config(text)
        assert result == {"key1": "value1", "key2": 42}

    def test_nested_objects(self):
        text = """
        outer = {
            inner = {
                deep = "value"
            }
        }
        """
        result = parse_spa_config(text)
        assert result["outer"]["inner"]["deep"] == "value"

    def test_quoted_strings_with_spaces(self):
        text = 'label = "FIR Convolver (4ch x 16k taps)"'
        result = parse_spa_config(text)
        assert result["label"] == "FIR Convolver (4ch x 16k taps)"

    def test_quoted_string_with_path(self):
        text = 'filename = "/etc/pi4audio/coeffs/combined_left_hp.wav"'
        result = parse_spa_config(text)
        assert result["filename"] == "/etc/pi4audio/coeffs/combined_left_hp.wav"

    def test_array_of_strings(self):
        text = 'items = [ "foo" "bar" "baz" ]'
        result = parse_spa_config(text)
        assert result["items"] == ["foo", "bar", "baz"]

    def test_array_of_objects(self):
        text = """
        items = [
            { name = "a" value = 1 }
            { name = "b" value = 2 }
        ]
        """
        result = parse_spa_config(text)
        assert len(result["items"]) == 2
        assert result["items"][0]["name"] == "a"
        assert result["items"][1]["value"] == 2

    def test_unquoted_values(self):
        text = "type = builtin"
        result = parse_spa_config(text)
        assert result["type"] == "builtin"

    def test_numeric_values(self):
        text = """
        int_val = 4
        float_val = 0.001
        """
        result = parse_spa_config(text)
        assert result["int_val"] == 4
        assert isinstance(result["int_val"], int)
        assert result["float_val"] == 0.001
        assert isinstance(result["float_val"], float)

    def test_boolean_values(self):
        text = """
        yes = true
        no = false
        """
        result = parse_spa_config(text)
        assert result["yes"] is True
        assert result["no"] is False

    def test_dotted_keys(self):
        text = """
        node.name = "foo"
        session.suspend-timeout-seconds = 0
        """
        result = parse_spa_config(text)
        assert result["node.name"] == "foo"
        assert result["session.suspend-timeout-seconds"] == 0

    def test_key_value_without_equals(self):
        text = """
        type   builtin
        name   conv_left_hp
        """
        result = parse_spa_config(text)
        assert result["type"] == "builtin"
        assert result["name"] == "conv_left_hp"

    def test_empty_object(self):
        text = "obj = {}"
        result = parse_spa_config(text)
        assert result["obj"] == {}

    def test_empty_array(self):
        text = "arr = []"
        result = parse_spa_config(text)
        assert result["arr"] == []

    def test_no_context_modules_raises(self):
        config = {"other": "data"}
        with pytest.raises(ValueError, match="No context.modules"):
            extract_filter_chain_topology(config)

    def test_escaped_quote_in_string(self):
        text = r'msg = "say \"hello\""'
        result = parse_spa_config(text)
        assert result["msg"] == 'say "hello"'

    def test_inline_object_in_array(self):
        text = """
        links = [
            { output = "conv:Out" input = "gain:In" }
        ]
        """
        result = parse_spa_config(text)
        assert result["links"][0]["output"] == "conv:Out"
        assert result["links"][0]["input"] == "gain:In"
