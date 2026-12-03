#!/usr/bin/env python3
"""US-183 tests for the declarative Mixxx settings (stdlib unittest).

Run by nix/checks/mixxx-preseed.nix with the files the Pi 5 configuration
really installs, passed in the environment:
  PRESEED_SOUNDCONFIG  the soundconfig.xml in mixxx-preseed's ExecStart
  PRESEED_MANAGED_CFG  the managed mixxx.cfg keys (version substituted)
  PRESEED_DB           the seeded mixxxdb.sqlite
  PRESEED_SCHEMA       Mixxx's res/schema.xml (the running Mixxx's source)
  MIXXX_VERSION, MUSIC_DIR, SPEAKER_CHANNELS (GraphManager's layout),
  SOUND_JACK_DEVICE, JACK_SELF_CONNECT (the deployed jack.conf.d mode), MIXXX_EXECSTART, LABWC_AUTOSTART
Without them only the self-contained tests run (python3 test_mixxx_preseed.py).
"""
import importlib.util
import json
import os
import re
import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
_s = importlib.util.spec_from_file_location("mixxx_preseed", os.path.join(HERE, "mixxx_preseed.py"))
P = importlib.util.module_from_spec(_s)
_s.loader.exec_module(P)
ENV = os.environ.get

MINI_SCHEMA = """<schema>
 <revision version="1"><sql>CREATE TABLE settings (name TEXT UNIQUE NOT NULL, value TEXT);
   CREATE TABLE directories (directory TEXT UNIQUE)</sql></revision>
 <revision version="2" min_compatible="1"><sql>CREATE TABLE library (id INTEGER PRIMARY KEY)</sql></revision>
</schema>"""


class MergeCfg(unittest.TestCase):
    MANAGED = "[Config]\nVersion 2.5.3\nshow_menubar_hint 0\n\n[Library]\nRescanOnStartup 0\n"

    def test_empty_gets_managed_keys(self):
        g = dict((k, dict(v)) for k, v in P.parse_cfg(P.merge_cfg("", self.MANAGED)))
        self.assertEqual(g["[Config]"], {"Version": "2.5.3", "show_menubar_hint": "0"})
        self.assertEqual(g["[Library]"], {"RescanOnStartup": "0"})

    def test_user_keys_kept_managed_overridden(self):
        cur = "[Config]\nVersion 2.4.0\nResizableSkin LateNight\n\n[Master]\nnum_decks 4\n"
        g = dict((k, dict(v)) for k, v in P.parse_cfg(P.merge_cfg(cur, self.MANAGED)))
        self.assertEqual(g["[Config]"]["Version"], "2.5.3")
        self.assertEqual(g["[Config]"]["ResizableSkin"], "LateNight")
        self.assertEqual(g["[Master]"], {"num_decks": "4"})

    def test_value_with_spaces_kept(self):
        cur = "[Recording]\nPath /home/ela/My Recordings\n"
        out = P.merge_cfg(cur, self.MANAGED)
        self.assertIn("Path /home/ela/My Recordings\n", out)

    def test_idempotent(self):
        once = P.merge_cfg("[X]\na 1\n", self.MANAGED)
        self.assertEqual(once, P.merge_cfg(once, self.MANAGED))


class RepairFlag(unittest.TestCase):
    """Architect a222e188 (b): the one-off DB repair of Mixxx's skipped 2.5->2.6 upgrade."""
    NEW = "[Config]\nVersion 2.7.0-alpha\n"

    def test_set_once_from_2_5(self):
        self.assertEqual(P.repair_flag("[Config]\nVersion 2.5.6\n", self.NEW), "[TrackCollection]\nRepairDatabaseOnNextRestart 1\n")
        self.assertTrue(P.repair_flag("[Config]\nVersion 2.5.3\n", self.NEW))

    def test_not_set(self):
        self.assertEqual(P.repair_flag("[Config]\nVersion 2.7.0-alpha\n", self.NEW), "")   # 2nd boot
        self.assertEqual(P.repair_flag("[Config]\nVersion 2.6.0\n", self.NEW), "")
        self.assertEqual(P.repair_flag("", self.NEW), "")                                   # fresh: seeded DB
        self.assertEqual(P.repair_flag("[Config]\nVersion 2.5.3\n", "[Config]\nVersion 2.5.6\n"), "")  # pw-jack fallback
        self.assertEqual(P.repair_flag("[Config]\nVersion junk\n", self.NEW), "")

    def test_install_sets_it_once_and_keeps_mixxx_clearing(self):
        with tempfile.TemporaryDirectory() as t:
            sc, mc, db, home = (os.path.join(t, n) for n in ("sc.xml", "m.cfg", "db.sqlite", "home"))
            open(sc, "w").write("<a/>"); open(mc, "w").write(self.NEW); open(db, "w").write("")
            os.makedirs(home); open(os.path.join(home, "mixxx.cfg"), "w").write("[Config]\nVersion 2.5.6\n")
            open(os.path.join(home, "mixxxdb.sqlite"), "w").write("")
            P.install(home, sc, mc, db)
            g = P.parse_cfg(open(os.path.join(home, "mixxx.cfg")).read())
            self.assertEqual(P.cfg_value(g, "[Config]", "Version"), "2.7.0-alpha")
            self.assertEqual(P.cfg_value(g, "[TrackCollection]", "RepairDatabaseOnNextRestart"), "1")
            # Mixxx clears the flag after the repair; the next boot must not set it again.
            cfg = open(os.path.join(home, "mixxx.cfg")).read().replace("RepairDatabaseOnNextRestart 1", "RepairDatabaseOnNextRestart 0")
            open(os.path.join(home, "mixxx.cfg"), "w").write(cfg)
            P.install(home, sc, mc, db)
            g = P.parse_cfg(open(os.path.join(home, "mixxx.cfg")).read())
            self.assertEqual(P.cfg_value(g, "[TrackCollection]", "RepairDatabaseOnNextRestart"), "0")


class BuildDbAndInstall(unittest.TestCase):
    def test_build_db_and_install(self):
        with tempfile.TemporaryDirectory() as t:
            schema = os.path.join(t, "schema.xml")
            open(schema, "w").write(MINI_SCHEMA)
            db = os.path.join(t, "seed.sqlite")
            self.assertEqual(P.build_db(schema, "/home/ela/Music", db), 2)
            c = sqlite3.connect(db)
            self.assertEqual(c.execute("SELECT directory FROM directories").fetchall(), [("/home/ela/Music",)])
            self.assertEqual(c.execute("SELECT value FROM settings WHERE name='mixxx.schema.version'").fetchone(), ("2",))
            c.close()
            sc, mc, home = os.path.join(t, "sc.xml"), os.path.join(t, "m.cfg"), os.path.join(t, "home", ".mixxx")
            open(sc, "w").write("<a/>")
            open(mc, "w").write("[Config]\nVersion 9\n")
            P.install(home, sc, mc, db)
            self.assertEqual(open(os.path.join(home, "soundconfig.xml")).read(), "<a/>")
            # the user's library survives the next boot; soundconfig is replaced
            c = sqlite3.connect(os.path.join(home, "mixxxdb.sqlite"))
            c.execute("INSERT INTO directories (directory) VALUES ('/mnt/usb')"); c.commit(); c.close()
            open(os.path.join(home, "soundconfig.xml"), "w").write("<edited/>")
            open(os.path.join(home, "mixxx.cfg"), "a").write("\n[User]\nk v\n")
            P.install(home, sc, mc, db)
            c = sqlite3.connect(os.path.join(home, "mixxxdb.sqlite"))
            self.assertEqual(len(c.execute("SELECT * FROM directories").fetchall()), 2)
            c.close()
            self.assertEqual(open(os.path.join(home, "soundconfig.xml")).read(), "<a/>")
            self.assertIn("[User]\nk v", open(os.path.join(home, "mixxx.cfg")).read())

    def test_build_db_refuses_existing(self):
        with tempfile.TemporaryDirectory() as t:
            schema = os.path.join(t, "s.xml"); open(schema, "w").write(MINI_SCHEMA)
            db = os.path.join(t, "x.sqlite"); open(db, "w").write("")
            with self.assertRaises(FileExistsError):
                P.build_db(schema, "/m", db)


NATIVE_APP_KEYS = {
    ("[App]", "pipewire"): "1",
    ("[App]", "pipewire_patchbay_sync"): "1",
    ("[App]", "force_buffer_size"): "0",
    ("[App]", "force_samplerate"): "0",
    # Architect a222e188 (a): the skipped 2.5->2.6 waveform migration, pinned.
    ("[Waveform]", "WaveformType"): "12",
    ("[Waveform]", "use_hardware_acceleration"): "3",
    ("[Waveform]", "waveform_options"): "0",
}


@unittest.skipUnless(ENV("PRESEED_SOUNDCONFIG"), "needs the installed files (nix check)")
class Installed(unittest.TestCase):
    native = ENV("MIXXX_NATIVE") == "1"

    def test_soundconfig_drift(self):
        if self.native:
            # WS-B, AE B1: API PipeWire and NO device. Mixxx can then link nowhere by itself
            # (with pipewire_patchbay_sync 1 it would not anyway); GM links its Main/Headphones ports.
            r = ET.parse(ENV("PRESEED_SOUNDCONFIG")).getroot()
            self.assertEqual(r.tag, "SoundManagerConfig")
            self.assertEqual(r.get("api"), "PipeWire")
            self.assertEqual(r.get("samplerate"), "48000")
            self.assertEqual(list(r), [], "no SoundDevice, input or output element")
            return
        """AE drift conditions (US-183 AC2): API JACK, Master offset 0 width 2, Headphones offset 4 width 2;
        one device = the USBStreamer JACK client with F-318 ignore-external deployed; no inputs; HP offset == GraphManager's HP port (out_<speaker channels>)."""
        r = ET.parse(ENV("PRESEED_SOUNDCONFIG")).getroot()
        self.assertEqual(r.tag, "SoundManagerConfig")
        self.assertEqual(r.get("api"), "JACK Audio Connection Kit")
        self.assertEqual(r.get("samplerate"), "48000")
        devs = r.findall("SoundDevice")
        self.assertEqual(len(devs), 1)
        # The JACK client with physical playback ports (PortAudio lists only those); F-318 makes its own links no-ops.
        self.assertEqual(devs[0].get("name"), ENV("SOUND_JACK_DEVICE"))
        self.assertNotRegex(devs[0].get("name"), r"(?i)^(hw:|plughw|default|sysdefault|front:)")
        self.assertEqual(ENV("JACK_SELF_CONNECT"), "ignore-external", "the device is the hardware: F-318 must hold")
        self.assertEqual(devs[0].findall("input"), [])
        outs = sorted((o.get("type"), o.get("channel"), o.get("channel_count")) for o in devs[0].findall("output"))
        self.assertEqual(outs, [("Headphones", "4", "2"), ("Master", "0", "2")])
        self.assertEqual(int(ENV("SPEAKER_CHANNELS")), 4, "GM's HP ports are out_<n>/out_<n+1>; the XML says 4")

    def test_managed_cfg_exact(self):
        g = P.parse_cfg(open(ENV("PRESEED_MANAGED_CFG")).read())
        keys = {(grp, k): v for grp, items in g for k, v in items}
        extra = NATIVE_APP_KEYS if self.native else {}
        self.assertEqual(keys, {**extra,
            ("[Config]", "Version"): ENV("MIXXX_VERSION"),
            ("[Config]", "show_menubar_hint"): "0",
            ("[Config]", "hide_menubar"): "1",
            ("[Config]", "StartInFullscreen"): "1",
            ("[Library]", "RescanOnStartup"): "0",
            ("[Library]", "ShowITunesLibrary"): "0",
            ("[Library]", "ShowRekordboxLibrary"): "0",
            ("[Library]", "ShowSeratoLibrary"): "0",
            ("[Library]", "ShowTraktorLibrary"): "0",
            ("[Library]", "ShowBansheeLibrary"): "0",
            ("[Library]", "ShowRhythmboxLibrary"): "0",
            ("[Library]", "SyncTrackMetadataExport"): "0",
            ("[Library]", "SeratoMetadataExport"): "0",
            ("[ReplayGain]", "ReplayGainEnabled"): "0",
            ("[ReplayGain]", "InitialReplayGainBoost"): "0",
            ("[ReplayGain]", "InitialDefaultBoost"): "0",
            ("[Controller]", "DJControl_Mix_Ultra_MIDI_1"): "1",
            ("[ControllerPreset]", "DJControl_Mix_Ultra_MIDI_1"): "Hercules-DJControl-MIX-Ultra.midi.xml",
        })
        # worker-6 ca0fbef2: these three pin ReplayGain OFF / its boosts to 0;
        # they can only lower the level, so they are exempt from the name ban.
        RG_PINNED = {("[ReplayGain]", "ReplayGainEnabled"), ("[ReplayGain]", "InitialReplayGainBoost"),
                     ("[ReplayGain]", "InitialDefaultBoost")}
        for grp, k in keys:   # AE 60e81d98 P3, Architect A3
            if (grp, k) in RG_PINNED:
                self.assertEqual(keys[(grp, k)], "0")
                continue
            self.assertNotRegex(grp + k, r"(?i)vol|gain|pregain|master|headphone|eq|crossfader|autodj")

    def test_seed_db(self):
        # Architect A4: the seed's schema version == the packaged Mixxx's max revision (a Mixxx bump fails here)
        revs = [int(x.get("version")) for x in ET.parse(ENV("PRESEED_SCHEMA")).getroot().findall("revision")]
        c = sqlite3.connect("file:" + ENV("PRESEED_DB") + "?mode=ro", uri=True)
        self.assertEqual(c.execute("SELECT value FROM settings WHERE name='mixxx.schema.version'").fetchone(), (str(max(revs)),))
        self.assertEqual(c.execute("SELECT directory FROM directories").fetchall(), [(ENV("MUSIC_DIR"),)])
        self.assertEqual(c.execute("SELECT COUNT(*) FROM library").fetchone(), (0,))
        c.close()

    def test_mixxx_execstart(self):
        e = ENV("MIXXX_EXECSTART")
        if self.native:
            # Port names are translated path names: --locale C keeps "Main"/"Headphones" (Architect A3).
            # F-584 patch: the PipeWire backend no longer needs --developer, so it must be absent.
            # --log-level warning: Mixxx's default journal level, kept explicit.
            self.assertRegex(e, r"^\S+/bin/mixxx --full-screen --locale C --log-level warning$")
            self.assertNotIn("--developer", e)
            self.assertNotIn("pw-jack", e)
            env = json.loads(ENV("MIXXX_ENV"))
            self.assertEqual((env.get("LANG"), env.get("LC_ALL")), ("C.UTF-8", "C.UTF-8"))
            self.assertNotIn("PIPEWIRE_PROPS", env, "would override the D-087 filter.rules at connect")
        else:
            self.assertRegex(e, r"/bin/pw-jack \S+/bin/mixxx --full-screen$")
        self.assertNotIn("start-autodj", e)

    def test_mixxx_bound_to_pipewire(self):
        """Architect plan r2: BindsTo= + PartOf= + After= pipewire.service on mixxx.service."""
        u = json.loads(ENV("MIXXX_UNIT_DEPS"))
        for k in ("bindsTo", "partOf", "after"):
            self.assertIn("pipewire.service", u[k], k)

    def test_graph_manager_port_naming(self):
        want = "native" if self.native else "jack"
        self.assertEqual(ENV("GM_MIXXX_PORTS"), want)
        self.assertRegex(ENV("GM_EXECSTART"), r"--mixxx-ports " + want + r"(\s|$)")

    def test_mixxx_never_driver_rule(self):
        """D-087 + AE N1: the deployed client.conf.d rule sets node.driver = false, priority.driver = 0 and
        node.autoconnect = false on node "Mixxx", and no target.object (anywhere in the file)."""
        t = "\n".join(l.split("#", 1)[0] for l in open(ENV("CLIENT_NEVER_DRIVER_CONF")).read().splitlines())
        m = re.search(r'filter\.rules\s*=\s*\[\s*\{\s*matches\s*=\s*\[\s*\{\s*node\.name\s*=\s*"Mixxx"\s*\}\s*\]'
                      r'\s*actions\s*=\s*\{\s*update-props\s*=\s*\{([^}]*)\}', t)
        self.assertIsNotNone(m, "filter.rules for node.name Mixxx with update-props")
        props = dict(re.findall(r'([\w.]+)\s*=\s*(\S+)', m.group(1)))
        self.assertEqual(props, {"node.driver": "false", "priority.driver": "0", "node.autoconnect": "false"})
        self.assertNotRegex(t, r"target\.object|node\.target", "no link target for the Mixxx filter")

    def test_labwc_autostart(self):
        lines = [l for l in ENV("LABWC_AUTOSTART").splitlines() if l.strip()]
        imp = [i for i, l in enumerate(lines) if "import-environment" in l and "WAYLAND_DISPLAY" in l]
        st = [i for i, l in enumerate(lines) if re.search(r"systemctl --user --no-block start mixxx\.service$", l)]
        self.assertEqual(len(st), 1)
        self.assertTrue(imp and imp[0] < st[0], "Mixxx must start after WAYLAND_DISPLAY is imported")


@unittest.skipUnless(ENV("CONVOLVER_CONF"), "needs the deployed convolver conf (nix check)")
class SpeakerLimiter(unittest.TestCase):
    """Limiter r4 (AE 6edb243d on r2 5ed405ab): on each speaker channel
    conv_* -> gain_* -> limiter -> backstop clamp_* -> out, and nothing
    bypasses the limiter (it is the last level-changing stage)."""
    CH = {"left_hp": ("limiter_mains", "in_l", "out_l"), "right_hp": ("limiter_mains", "in_r", "out_r"),
          "sub1_lp": ("limiter_sub1", "in", "out"), "sub2_lp": ("limiter_sub2", "in", "out")}

    def setUp(self):
        self.t = open(ENV("CONVOLVER_CONF")).read()
        self.links = re.findall(r'\{\s*output\s*=\s*"([^"]+)"\s+input\s*=\s*"([^"]+)"\s*\}', self.t)

    def test_chain(self):
        for c, (lim, pin, pout) in self.CH.items():
            # F-348 C5: conv -> delay -> gain on every speaker channel.
            self.assertIn((f"conv_{c}:Out", f"delay_{c}:In"), self.links)
            self.assertIn((f"delay_{c}:Out", f"gain_{c}:In"), self.links)
            self.assertNotIn((f"conv_{c}:Out", f"gain_{c}:In"), self.links)
            # F-642 (AE r2 89904a37): gain -> scrub -> limiter.
            self.assertIn((f"gain_{c}:Out", f"scrub_{c}:In"), self.links)
            self.assertIn((f"scrub_{c}:Out", f"{lim}:{pin}"), self.links)
            self.assertIn((f"{lim}:{pout}", f"clamp_{c}:In"), self.links)
            into_clamp = [o for o, i in self.links if i == f"clamp_{c}:In"]
            self.assertEqual(into_clamp, [f"{lim}:{pout}"], f"clamp_{c} fed only by its limiter")
            from_gain = [i for o, i in self.links if o == f"gain_{c}:Out"]
            self.assertEqual(from_gain, [f"scrub_{c}:In"], f"gain_{c} feeds only its scrub")
            from_scrub = [i for o, i in self.links if o == f"scrub_{c}:Out"]
            self.assertEqual(from_scrub, [f"{lim}:{pin}"], f"scrub_{c} feeds only its limiter")
            self.assertIn(f'"clamp_{c}:Out"', self.t)
            self.assertNotIn(f'"gain_{c}:Out"\n', self.t.split("outputs")[-1])

    def test_limiter_nodes_pinned(self):
        for lim in ("limiter_mains", "limiter_sub1", "limiter_sub2"):
            m = re.search(r'type\s*=\s*lv2\s+name\s*=\s*' + lim + r'\s+plugin\s*=\s*"([^"]+)"\s+control\s*=\s*\{([^}]*)\}', self.t)
            self.assertIsNotNone(m, lim)
            ctl = {k: float(v) for k, v in re.findall(r'"(\w+)"\s*=\s*(-?[0-9.e-]+)', m.group(2))}
            self.assertEqual({k: ctl[k] for k in ("ovs", "lk", "at", "rt", "mode", "knee", "boost", "alr", "g_in", "g_out", "dith")},
                             {"ovs": 0, "lk": 2.0, "at": 2.0, "rt": 20.0, "mode": 1, "knee": 1.0,
                              "boost": 0, "alr": 0, "g_in": 1.0, "g_out": 1.0, "dith": 0}, lim)
            self.assertTrue(0.003981 <= ctl["th"] < 1.0, (lim, ctl["th"]))

    def test_backstop_clamps(self):
        """Each backstop sits 0.5 dB above its limiter's threshold, except a
        SILENT slot (no speaker / no power data, owner rule #99): clamp 0."""
        th = {lim: float(re.search(r'name\s*=\s*' + lim + r'\s+plugin[^{]*\{[^}]*"th"\s*=\s*([0-9.e-]+)', self.t).group(1))
              for lim in ("limiter_mains", "limiter_sub1", "limiter_sub2")}
        for c, (lim, _, _) in self.CH.items():
            m = re.search(r'name\s*=\s*clamp_' + c + r'\s+label\s*=\s*clamp\s+control\s*=\s*\{([^}]*)\}', self.t)
            self.assertIsNotNone(m, c)
            ctl = dict(re.findall(r'"(\w+)"\s*=\s*(-?[0-9.e-]+)', m.group(1)))
            if float(ctl["Max"]) == 0.0:
                self.assertEqual(th[lim], 0.003981, f"silent clamp_{c} with a live limiter th")
                continue
            self.assertAlmostEqual(float(ctl["Max"]), th[lim] * 10 ** (0.5 / 20), delta=th[lim] * 1e-4)
            self.assertEqual(float(ctl["Min"]), -float(ctl["Max"]))

    def test_gain_defaults_still_zero(self):
        """D-063: every gain_* Mult default stays 0.0 (the limiter changes no gain)."""
        g = re.findall(r'name\s*=\s*(gain_\w+)\s+label\s*=\s*linear\s+control\s*=\s*\{\s*"Mult"\s*=\s*(-?[0-9.]+)', self.t)
        self.assertEqual(len(g), 8)
        self.assertTrue(all(float(v) == 0.0 for _, v in g), g)


if __name__ == "__main__":
    unittest.main(verbosity=2)
