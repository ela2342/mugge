/*
 * lv2host: a minimal offline LV2 host for the limiter check (AE limiter r4 Q2).
 *
 * lilv's lv2apply instantiates plugins with NO features (NULL), so a plugin
 * that requires urid:map (the LSP limiters do) crashes instead of failing
 * cleanly (CI 46209646631: SIGSEGV). This host provides urid:map, as
 * PipeWire's filter-chain does, and otherwise does what lv2apply does:
 *
 *   lv2host -i IN.wav -o OUT.wav [-c SYMBOL VALUE]... PLUGIN_URI
 *
 * Audio input ports take the file's channels in port order (the channel
 * count must match), audio outputs go to the output file (float). Control
 * inputs get their default or the -c value (a -c naming no control input is
 * an error: a misspelled pinned setting must never run on defaults; exit 1
 * when the file's channels differ from the audio inputs or there is no audio
 * output); control outputs and atom ports
 * get scratch buffers (atom ports are connectionOptional in LSP, an empty
 * sequence is given anyway). After the run, each control output is printed
 * to stdout as "out SYMBOL VALUE" (F-627: the limiters' out_latency).
 */
#include <lilv/lilv.h>
#include <lv2/atom/atom.h>
#include <lv2/urid/urid.h>
#include <sndfile.h>

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define BLOCK 512
#define MAX_URIDS 1024
#define ATOM_CAP 65536

static char *uris[MAX_URIDS];
static unsigned n_uris;

static LV2_URID map_uri(LV2_URID_Map_Handle h, const char *uri) {
    (void)h;
    for (unsigned i = 0; i < n_uris; i++)
        if (!strcmp(uris[i], uri)) return i + 1;
    if (n_uris == MAX_URIDS) return 0;
    uris[n_uris] = strdup(uri);
    return ++n_uris;
}

static void die(const char *msg) {
    fprintf(stderr, "lv2host: %s\n", msg);
    exit(1);
}

int main(int argc, char **argv) {
    const char *in_path = NULL, *out_path = NULL, *uri = NULL;
    const char *csym[64];
    float cval[64];
    int cused[64] = {0};
    int nc = 0;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "-i") && i + 1 < argc) in_path = argv[++i];
        else if (!strcmp(argv[i], "-o") && i + 1 < argc) out_path = argv[++i];
        else if (!strcmp(argv[i], "-c") && i + 2 < argc && nc < 64) {
            csym[nc] = argv[++i];
            cval[nc++] = strtof(argv[++i], NULL);
        } else uri = argv[i];
    }
    if (!in_path || !out_path || !uri) die("usage: lv2host -i IN -o OUT [-c SYM VAL]... URI");

    SF_INFO in_info = {0};
    SNDFILE *in = sf_open(in_path, SFM_READ, &in_info);
    if (!in) die("cannot open input");

    LilvWorld *world = lilv_world_new();
    lilv_world_load_all(world);
    LilvNode *uri_node = lilv_new_uri(world, uri);
    const LilvPlugin *plugin = lilv_plugins_get_by_uri(lilv_world_get_all_plugins(world), uri_node);
    if (!plugin) die("plugin not found (LV2_PATH?)");

    LilvNode *audio = lilv_new_uri(world, LV2_CORE__AudioPort);
    LilvNode *control = lilv_new_uri(world, LV2_CORE__ControlPort);
    LilvNode *input = lilv_new_uri(world, LV2_CORE__InputPort);
    LilvNode *atom_port = lilv_new_uri(world, LV2_ATOM__AtomPort);

    uint32_t n_ports = lilv_plugin_get_num_ports(plugin);
    float *defaults = calloc(n_ports, sizeof(float));
    lilv_plugin_get_port_ranges_float(plugin, NULL, NULL, defaults);
    float *ctl = calloc(n_ports, sizeof(float));
    int n_ain = 0, n_aout = 0;
    for (uint32_t p = 0; p < n_ports; p++) {
        const LilvPort *port = lilv_plugin_get_port_by_index(plugin, p);
        if (lilv_port_is_a(plugin, port, audio)) {
            if (lilv_port_is_a(plugin, port, input)) n_ain++; else n_aout++;
        }
    }
    /* Arch A3: the port list and the channel/stride facts, on stdout. */
    for (uint32_t p = 0; p < n_ports; p++) {
        const LilvPort *port = lilv_plugin_get_port_by_index(plugin, p);
        printf("port %u %s %s %s\n", p, lilv_node_as_string(lilv_port_get_symbol(plugin, port)),
               lilv_port_is_a(plugin, port, audio) ? "audio" :
               lilv_port_is_a(plugin, port, control) ? "control" :
               lilv_port_is_a(plugin, port, atom_port) ? "atom" : "other",
               lilv_port_is_a(plugin, port, input) ? "in" : "out");
    }
    printf("info n_ain %d n_aout %d file_channels %d file_frames %lld\n",
           n_ain, n_aout, in_info.channels, (long long)in_info.frames);
    if (n_ain != in_info.channels) die("input channels != plugin audio inputs");
    if (n_aout < 1) die("plugin has no audio output");

    LV2_URID_Map map = {NULL, map_uri};
    LV2_Feature map_feature = {LV2_URID__map, &map};
    const LV2_Feature *features[] = {&map_feature, NULL};
    LilvInstance *inst = lilv_plugin_instantiate(plugin, in_info.samplerate, features);
    if (!inst) die("instantiate failed");

    float (*ain)[BLOCK] = calloc(n_ain ? n_ain : 1, sizeof *ain);
    float (*aout)[BLOCK] = calloc(n_aout ? n_aout : 1, sizeof *aout);
    int ai = 0, ao = 0;
    for (uint32_t p = 0; p < n_ports; p++) {
        const LilvPort *port = lilv_plugin_get_port_by_index(plugin, p);
        const char *sym = lilv_node_as_string(lilv_port_get_symbol(plugin, port));
        if (lilv_port_is_a(plugin, port, audio)) {
            if (lilv_port_is_a(plugin, port, input)) lilv_instance_connect_port(inst, p, ain[ai++]);
            else lilv_instance_connect_port(inst, p, aout[ao++]);
        } else if (lilv_port_is_a(plugin, port, control)) {
            ctl[p] = isnan(defaults[p]) ? 0.0f : defaults[p];
            if (lilv_port_is_a(plugin, port, input))
                for (int c = 0; c < nc; c++)
                    if (!strcmp(csym[c], sym)) { ctl[p] = cval[c]; cused[c] = 1; }
            lilv_instance_connect_port(inst, p, &ctl[p]);
        } else if (lilv_port_is_a(plugin, port, atom_port)) {
            LV2_Atom_Sequence *seq = calloc(1, ATOM_CAP);
            seq->atom.type = map_uri(NULL, LV2_ATOM__Sequence);
            seq->atom.size = lilv_port_is_a(plugin, port, input)
                ? sizeof(LV2_Atom_Sequence_Body) : ATOM_CAP - sizeof(LV2_Atom);
            lilv_instance_connect_port(inst, p, seq);
        } else {
            lilv_instance_connect_port(inst, p, NULL);
        }
    }

    /* AE + QE: a -c that names no control input must not run on defaults. */
    for (int c = 0; c < nc; c++)
        if (!cused[c]) {
            fprintf(stderr, "lv2host: unknown control symbol: %s\n", csym[c]);
            return 1;
        }

    SF_INFO out_info = in_info;
    out_info.channels = n_aout;
    out_info.format = SF_FORMAT_WAV | SF_FORMAT_FLOAT;
    SNDFILE *out = sf_open(out_path, SFM_WRITE, &out_info);
    if (!out) die("cannot open output");

    lilv_instance_activate(inst);
    float *ibuf = malloc(sizeof(float) * BLOCK * in_info.channels);
    float *obuf = malloc(sizeof(float) * BLOCK * (n_aout ? n_aout : 1));
    sf_count_t n;
    while ((n = sf_readf_float(in, ibuf, BLOCK)) > 0) {
        for (sf_count_t f = 0; f < n; f++)
            for (int c = 0; c < n_ain; c++) ain[c][f] = ibuf[f * n_ain + c];
        lilv_instance_run(inst, (uint32_t)n);
        for (sf_count_t f = 0; f < n; f++)
            for (int c = 0; c < n_aout; c++) obuf[f * n_aout + c] = aout[c][f];
        sf_writef_float(out, obuf, n);
    }
    for (uint32_t p = 0; p < n_ports; p++) {
        const LilvPort *port = lilv_plugin_get_port_by_index(plugin, p);
        if (lilv_port_is_a(plugin, port, control) && !lilv_port_is_a(plugin, port, input))
            printf("out %s %.9g\n", lilv_node_as_string(lilv_port_get_symbol(plugin, port)), ctl[p]);
    }
    lilv_instance_deactivate(inst);
    lilv_instance_free(inst);
    sf_close(out);
    sf_close(in);
    lilv_world_free(world);
    return 0;
}
