/* F-626: PipeWire's f32 -> s32 output conversion (audioconvert fmt-ops.h
 * FTOI, the C path aarch64 uses) maps every NON-FINITE sample (NaN, +-Inf;
 * AE r2) to 0, not to a clamp bound (full scale). Finite values unchanged,
 * finite overloads still clamp.
 * Build: cc -I<pw>/spa/include -I<pw>/spa/plugins/audioconvert test_ftoi_nan.c -lm
 * Exit 0 = pass. */
#include <float.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include "fmt-ops.h"

static int fails;

static void check_s32(const char *what, float in, int32_t want)
{
	int32_t got = F32_TO_S32(in);
	if (got != want) {
		printf("FAIL %s: F32_TO_S32(%g) = %d, want %d\n", what, (double)in, got, want);
		fails++;
	} else {
		printf("PASS %s: F32_TO_S32(%g) = %d\n", what, (double)in, got);
	}
}

int main(void)
{
	check_s32("NaN -> 0", NAN, 0);
	check_s32("-NaN -> 0", -NAN, 0);
	check_s32("+Inf -> 0", INFINITY, 0);
	check_s32("-Inf -> 0", -INFINITY, 0);
	check_s32("FLT_MAX (finite) clamps", FLT_MAX, (int32_t)S32_MAX_F2I);
	check_s32("-FLT_MAX (finite) clamps", -FLT_MAX, (int32_t)S32_MIN_F2I);
	check_s32("0 unchanged", 0.0f, 0);
	check_s32("+0.5 unchanged", 0.5f, (int32_t)lrintf(0.5f * S32_SCALE_F2I));
	check_s32("-0.25 unchanged", -0.25f, (int32_t)lrintf(-0.25f * S32_SCALE_F2I));
	check_s32("+2.0 clamps", 2.0f, (int32_t)S32_MAX_F2I);
	/* The other integer formats share FTOI. */
	if (F32_TO_S16(NAN) != 0) { printf("FAIL s16 NaN\n"); fails++; } else printf("PASS s16 NaN -> 0\n");
	if (F32_TO_S24_32(NAN) != 0) { printf("FAIL s24_32 NaN\n"); fails++; } else printf("PASS s24_32 NaN -> 0\n");
	if (F32_TO_U8(NAN) != U8_OFFS) { printf("FAIL u8 NaN\n"); fails++; } else printf("PASS u8 NaN -> silence (128)\n");
	/* AE r2: the dithered variant (the noise path) and Inf in the others. */
	if (F32_TO_S32_D(NAN, 3.0f) != 3) { printf("FAIL s32_D NaN (noise only)\n"); fails++; } else printf("PASS s32_D NaN -> the dither noise only\n");
	if (F32_TO_S32_D(INFINITY, 0.0f) != 0) { printf("FAIL s32_D +Inf\n"); fails++; } else printf("PASS s32_D +Inf -> 0\n");
	if (F32_TO_S16(INFINITY) != 0 || F32_TO_S16(-INFINITY) != 0) { printf("FAIL s16 Inf\n"); fails++; } else printf("PASS s16 +-Inf -> 0\n");
	if (F32_TO_S24_32(-INFINITY) != 0) { printf("FAIL s24_32 -Inf\n"); fails++; } else printf("PASS s24_32 -Inf -> 0\n");
	printf(fails ? "FAILED %d\n" : "OK\n", fails);
	return fails ? 1 : 0;
}
