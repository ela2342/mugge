/* F-626 / F-632 (AE r2 cdbe66bb, Arch 011d20a6): NaN / +-Inf through the
 * BUILT PipeWire plugins, the shipped binaries at their production flags
 * (audioconvert's fmt-ops-c.c is built with -Ofast). A separately compiled
 * copy of the code is exactly what hid the -Ofast fold, so this loads the
 * installed .so and drives it through its public entry points:
 *
 *   so_nonfinite_check audioconvert <.../audioconvert/libspa-audioconvert.so>
 *     the audioconvert node, 2 channels F32 DSP in -> S32 interleaved out
 *     (the USBStreamer / pw-record s32 path; on aarch64 conv_f32d_to_s32_c);
 *   so_nonfinite_check clamp <.../filter-graph/libspa-filter-graph-plugin-builtin.so>
 *     the filter-graph builtin "clamp" (clamp_run), limits -/+0.19.
 *
 * Every non-finite input must come out as EXACTLY 0; finite values as the
 * stock conversion gives them. Exit 0 = all PASS, 1 = a value FAILED
 * ("FAIL value" lines), 2 = the plugin could not be set up (not a result).
 * Build against the headers of the SAME PipeWire as the .so:
 *   cc -std=gnu11 -I<pw>/spa/include [-I<pw>/spa/plugins/filter-graph] \
 *      so_nonfinite_check.c -ldl -lm
 */
#include <dlfcn.h>
#include <errno.h>
#include <float.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <spa/utils/names.h>
#include <spa/utils/string.h>
#include <spa/support/plugin.h>
#include <spa/param/param.h>
#include <spa/param/audio/format.h>
#include <spa/param/audio/format-utils.h>
#include <spa/node/node.h>
#include <spa/node/io.h>
#include <spa/support/log-impl.h>

#ifdef WITH_FGA
#include "audio-plugin.h"
#endif

SPA_LOG_IMPL(logger);

#define N 8
#define SETUP(cond, ...) do { if (!(cond)) { fprintf(stderr, "SETUP " __VA_ARGS__); \
	fprintf(stderr, "\n"); exit(2); } } while (0)

static int fails;

static const struct spa_handle_factory *find_factory(void *dl, const char *name)
{
	spa_handle_factory_enum_func_t enum_func = dlsym(dl, SPA_HANDLE_FACTORY_ENUM_FUNC_NAME);
	const struct spa_handle_factory *f;
	uint32_t i = 0;
	SETUP(enum_func != NULL, "no %s", SPA_HANDLE_FACTORY_ENUM_FUNC_NAME);
	while (enum_func(&f, &i) == 1)
		if (spa_streq(f->name, name))
			return f;
	return NULL;
}

static void check(const char *what, double got, double want)
{
	int ok = got == want;
	printf("%s %s: got %.10g, want %.10g\n", ok ? "PASS" : "FAIL value", what, got, want);
	if (!ok)
		fails++;
}

/* The inputs: per channel N samples, the non-finite ones plus finite ones. */
static const char *names[2][N] = {
	{ "NaN", "+Inf", "-Inf", "-NaN", "0.5", "-0.5", "2.0 (finite overload)", "0" },
	{ "0.25", "NaN", "0", "+Inf", "-Inf", "FLT_MAX (finite)", "-2.0 (finite overload)", "NaN" },
};

static void fill(float in[2][N])
{
	float a[N] = { NAN, INFINITY, -INFINITY, -NAN, 0.5f, -0.5f, 2.0f, 0.0f };
	float b[N] = { 0.25f, NAN, 0.0f, INFINITY, -INFINITY, FLT_MAX, -2.0f, NAN };
	memcpy(in[0], a, sizeof(a));
	memcpy(in[1], b, sizeof(b));
}

/* S32 of the stock conversion for a finite value (fmt-ops.h: scale 2^31,
 * limits S25 << 7), 0 for a non-finite one. */
static double want_s32(float v)
{
	if (!isfinite(v))
		return 0.0;
	double x = rint((double)v * 2147483648.0);
	if (x < -2147483648.0) x = -2147483648.0;
	if (x > 2147483520.0) x = 2147483520.0;
	return x;
}

struct buffer {
	struct spa_buffer buffer;
	struct spa_data datas[1];
	struct spa_chunk chunks[1];
};

static void set_port_config(struct spa_node *node, enum spa_direction dir, uint32_t mode,
		struct spa_audio_info_raw *info)
{
	uint8_t buf[1024];
	struct spa_pod_builder b = SPA_POD_BUILDER_INIT(buf, sizeof(buf));
	struct spa_pod *format = spa_format_audio_raw_build(&b, SPA_PARAM_Format, info);
	struct spa_pod *param;
	int res;

	if (mode == SPA_PARAM_PORT_CONFIG_MODE_dsp)
		param = spa_pod_builder_add_object(&b,
			SPA_TYPE_OBJECT_ParamPortConfig, SPA_PARAM_PortConfig,
			SPA_PARAM_PORT_CONFIG_direction, SPA_POD_Id(dir),
			SPA_PARAM_PORT_CONFIG_mode, SPA_POD_Id(mode),
			SPA_PARAM_PORT_CONFIG_format, SPA_POD_Pod(format));
	else
		param = spa_pod_builder_add_object(&b,
			SPA_TYPE_OBJECT_ParamPortConfig, SPA_PARAM_PortConfig,
			SPA_PARAM_PORT_CONFIG_direction, SPA_POD_Id(dir),
			SPA_PARAM_PORT_CONFIG_mode, SPA_POD_Id(mode));
	res = spa_node_set_param(node, SPA_PARAM_PortConfig, 0, param);
	SETUP(res == 0, "PortConfig %d: %d", dir, res);

	if (mode == SPA_PARAM_PORT_CONFIG_MODE_convert) {
		res = spa_node_port_set_param(node, dir, 0, SPA_PARAM_Format, 0, format);
		SETUP(res == 0, "Format %d: %d", dir, res);
	} else {
		struct spa_pod_builder b2 = SPA_POD_BUILDER_INIT(buf, sizeof(buf));
		struct spa_pod *f = spa_format_audio_dsp_build(&b2, SPA_PARAM_Format,
			&SPA_AUDIO_INFO_DSP_INIT(.format = SPA_AUDIO_FORMAT_F32P));
		for (uint32_t i = 0; i < info->channels; i++) {
			res = spa_node_port_set_param(node, dir, i, SPA_PARAM_Format, 0, f);
			SETUP(res == 0, "DSP format port %u: %d", i, res);
		}
	}
}

static void use_buffer(struct spa_node *node, enum spa_direction dir, uint32_t port,
		struct buffer *b, void *data, uint32_t size, struct spa_io_buffers *io)
{
	struct spa_buffer *bufs[1] = { &b->buffer };
	int res;

	memset(b, 0, sizeof(*b));
	b->buffer.datas = b->datas;
	b->buffer.n_datas = 1;
	b->datas[0].type = SPA_DATA_MemPtr;
	b->datas[0].flags = dir == SPA_DIRECTION_INPUT ? SPA_DATA_FLAG_READABLE : SPA_DATA_FLAG_READWRITE;
	b->datas[0].fd = -1;
	b->datas[0].maxsize = size;
	b->datas[0].data = data;
	b->datas[0].chunk = &b->chunks[0];
	b->datas[0].chunk->size = dir == SPA_DIRECTION_INPUT ? size : 0;
	res = spa_node_port_use_buffers(node, dir, port, 0, bufs, 1);
	SETUP(res == 0, "use_buffers %d/%u: %d", dir, port, res);
	io->status = dir == SPA_DIRECTION_INPUT ? SPA_STATUS_HAVE_DATA : SPA_STATUS_NEED_DATA;
	io->buffer_id = dir == SPA_DIRECTION_INPUT ? 0 : SPA_ID_INVALID;
	res = spa_node_port_set_io(node, dir, port, SPA_IO_Buffers, io, sizeof(*io));
	SETUP(res == 0, "set_io %d/%u: %d", dir, port, res);
}

static void run_audioconvert(void *dl)
{
	const struct spa_handle_factory *f = find_factory(dl, SPA_NAME_AUDIO_CONVERT);
	struct spa_support support[1] = { SPA_SUPPORT_INIT(SPA_TYPE_INTERFACE_Log, &logger) };
	struct spa_dict_item items[] = { SPA_DICT_ITEM_INIT("clock.quantum-limit", "8192") };
	struct spa_handle *h;
	struct spa_node *node;
	void *iface;
	int res;
	float in[2][N];
	int32_t out[2 * N];
	struct buffer bin[2], bout;
	struct spa_io_buffers ioin[2], ioout;
	struct spa_command cmd;

	SETUP(f != NULL, "no %s factory", SPA_NAME_AUDIO_CONVERT);
	h = calloc(1, spa_handle_factory_get_size(f, NULL));
	res = spa_handle_factory_init(f, h, &SPA_DICT_INIT(items, 1), support, 1);
	SETUP(res >= 0, "init: %d", res);
	res = spa_handle_get_interface(h, SPA_TYPE_INTERFACE_Node, &iface);
	SETUP(res >= 0, "node interface: %d", res);
	node = iface;

	struct spa_audio_info_raw info = SPA_AUDIO_INFO_RAW_INIT(.format = SPA_AUDIO_FORMAT_F32,
		.rate = 48000, .channels = 2,
		.position = { SPA_AUDIO_CHANNEL_FL, SPA_AUDIO_CHANNEL_FR });
	set_port_config(node, SPA_DIRECTION_INPUT, SPA_PARAM_PORT_CONFIG_MODE_dsp, &info);
	info.format = SPA_AUDIO_FORMAT_S32;
	set_port_config(node, SPA_DIRECTION_OUTPUT, SPA_PARAM_PORT_CONFIG_MODE_convert, &info);

	cmd = SPA_NODE_COMMAND_INIT(SPA_NODE_COMMAND_Start);
	res = spa_node_send_command(node, &cmd);
	SETUP(res == 0, "start: %d", res);

	fill(in);
	memset(out, 0x55, sizeof(out));   /* never 0: a missing write cannot pass */
	for (uint32_t c = 0; c < 2; c++)
		use_buffer(node, SPA_DIRECTION_INPUT, c, &bin[c], in[c], sizeof(in[c]), &ioin[c]);
	use_buffer(node, SPA_DIRECTION_OUTPUT, 0, &bout, out, sizeof(out), &ioout);

	res = spa_node_process(node);
	SETUP(res & SPA_STATUS_HAVE_DATA, "process: %d", res);
	SETUP(ioout.status == SPA_STATUS_HAVE_DATA && bout.chunks[0].size == sizeof(out),
		"no output (status %d, %u bytes)", ioout.status, bout.chunks[0].size);

	fill(in);   /* the node may work in place; compare against fresh inputs */
	for (uint32_t i = 0; i < N; i++)
		for (uint32_t c = 0; c < 2; c++) {
			char what[96];
			snprintf(what, sizeof(what), "audioconvert F32->S32 ch%u %s", c, names[c][i]);
			check(what, (double)out[i * 2 + c], want_s32(in[c][i]));
		}
	spa_handle_clear(h);
	free(h);
}

#ifdef WITH_FGA
static void run_clamp(void *dl)
{
	const struct spa_handle_factory *f = find_factory(dl, "filter.graph.plugin.builtin");
	struct spa_support support[1] = { SPA_SUPPORT_INIT(SPA_TYPE_INTERFACE_Log, &logger) };
	/* clamp_run uses no DSP function; init only needs a non-NULL pointer. */
	static char dummy_dsp[64];
	char dsp_ptr[64];
	struct spa_handle *h;
	void *iface;
	int res;
	float in[2][N], out[N], ctl = 0.0f, notify = 0.0f, min = -0.19f, max = 0.19f;

	SETUP(f != NULL, "no filter.graph.plugin.builtin factory");
	snprintf(dsp_ptr, sizeof(dsp_ptr), "pointer:%p", (void *)dummy_dsp);
	struct spa_dict_item items[] = { SPA_DICT_ITEM_INIT("filter.graph.audio.dsp", dsp_ptr) };
	h = calloc(1, spa_handle_factory_get_size(f, NULL));
	res = spa_handle_factory_init(f, h, &SPA_DICT_INIT(items, 1), support, 1);
	SETUP(res >= 0, "init: %d", res);
	res = spa_handle_get_interface(h, SPA_TYPE_INTERFACE_FILTER_GRAPH_AudioPlugin, &iface);
	SETUP(res >= 0, "plugin interface: %d", res);
	const struct spa_fga_descriptor *d = spa_fga_plugin_make_desc(iface, "clamp");
	SETUP(d != NULL, "no clamp descriptor");
	void *inst = d->instantiate(iface, d, 48000, 0, NULL);
	SETUP(inst != NULL, "instantiate");
	/* Ports by name, as the descriptor lists them. */
	for (uint32_t p = 0; p < d->n_ports; p++) {
		const char *nm = d->ports[p].name;
		void *loc = spa_streq(nm, "Out") ? (void *)out : spa_streq(nm, "In") ? (void *)in[0] :
			spa_streq(nm, "Notify") ? (void *)&notify : spa_streq(nm, "Control") ? (void *)&ctl :
			spa_streq(nm, "Min") ? (void *)&min : spa_streq(nm, "Max") ? (void *)&max : NULL;
		SETUP(loc != NULL, "unknown clamp port %s", nm);
		d->connect_port(inst, d->ports[p].index, loc);
	}
	if (d->activate)
		d->activate(inst);
	for (uint32_t c = 0; c < 2; c++) {
		fill(in);
		if (c == 1)
			memcpy(in[0], in[1], sizeof(in[0]));
		float src[N];
		memcpy(src, in[0], sizeof(src));
		memset(out, 0x55, sizeof(out));
		d->run(inst, N);
		for (uint32_t i = 0; i < N; i++) {
			char what[96];
			double want = !isfinite(src[i]) ? 0.0 : src[i] < min ? min : src[i] > max ? max : src[i];
			snprintf(what, sizeof(what), "clamp -/+0.19 %s", names[c][i]);
			check(what, (double)out[i], want);
		}
	}
	if (d->cleanup)
		d->cleanup(inst);
	spa_handle_clear(h);
	free(h);
}
#endif

int main(int argc, char *argv[])
{
	SETUP(argc == 3, "usage: %s audioconvert|clamp <plugin.so>", argv[0]);
	void *dl = dlopen(argv[2], RTLD_NOW | RTLD_LOCAL);
	SETUP(dl != NULL, "dlopen %s: %s", argv[2], dlerror());
	logger.log.level = SPA_LOG_LEVEL_WARN;
	if (spa_streq(argv[1], "audioconvert"))
		run_audioconvert(dl);
#ifdef WITH_FGA
	else if (spa_streq(argv[1], "clamp"))
		run_clamp(dl);
#endif
	else
		SETUP(0, "unknown target %s", argv[1]);
	printf(fails ? "FAILED %d\n" : "OK\n", fails);
	return fails ? 1 : 0;
}
