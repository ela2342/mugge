/* F-632: PipeWire's builtin "clamp" (filter-graph plugin_builtin.c
 * clamp_run) must map a NaN sample to 0, not to its lower limit
 * (SPA_CLAMPF = fminf(fmaxf(v, min), max), and fmaxf(NaN, min) = min: a
 * sustained DC offset at -(limit) on the speaker). +-Inf still clamp;
 * values inside the limits are unchanged.
 *
 * clamp_run.inc is clamp_run() extracted verbatim from the source under
 * test (nix/checks/pipewire-ftoi-nan.nix), compiled against this stub of
 * its instance struct. Exit 0 = all pass.
 */
#include <math.h>
#include <stdio.h>
#include <spa/utils/defs.h>

struct builtin {
	float *port[6];
};

#include "clamp_run.inc"

static int fails;

static void check(const char *what, float got, float want)
{
	int ok = (isnan(want) ? isnan(got) : got == want);
	printf("%s %s: got %g, want %g\n", ok ? "PASS" : "FAIL", what, got, want);
	if (!ok)
		fails++;
}

int main(void)
{
	/* The backstop on sub 1: limits -/+0.19 (about th + 0.5 dB). */
	float min = -0.19f, max = 0.19f;
	float in[] = { NAN, -NAN, INFINITY, -INFINITY, 0.0f, 0.1f, -0.1f, 0.5f, -0.5f };
	float want[] = { 0.0f, 0.0f, 0.19f, -0.19f, 0.0f, 0.1f, -0.1f, 0.19f, -0.19f };
	const char *name[] = { "NaN -> 0", "-NaN -> 0", "+Inf -> max", "-Inf -> min",
		"0 unchanged", "0.1 unchanged", "-0.1 unchanged", "0.5 -> max", "-0.5 -> min" };
	unsigned long n = sizeof(in) / sizeof(in[0]);
	float out[sizeof(in) / sizeof(in[0])];
	struct builtin impl = { { out, in, NULL, NULL, &min, &max } };

	clamp_run(&impl, n);
	for (unsigned long i = 0; i < n; i++)
		check(name[i], out[i], want[i]);
	if (fails) {
		printf("FAILED %d\n", fails);
		return 1;
	}
	printf("OK\n");
	return 0;
}
