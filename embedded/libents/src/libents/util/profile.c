#include "profile.h"

const char profile_global_prefix[] = "PROFILE";

static const char kCalibSmall[] = "SMALL_032";
static const char kCalibMedium[] =
    "MEDIUM_064_XXXXXXXXXXXXXXXXXXXXXXXXXXXXXX";
static const char kCalibLarge[] =
    "LARGE_128_XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
    "XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX";

void profile_init(void) {
#if PROFILE_ENABLE
  profile_start_fn("CALIB", kCalibSmall, "c", 0);
  profile_end_fn("CALIB", kCalibSmall, "c", 0);

  profile_start_fn("CALIB", kCalibMedium, "c", 0);
  profile_end_fn("CALIB", kCalibMedium, "c", 0);

  profile_start_fn("CALIB", kCalibLarge, "c", 0);
  profile_end_fn("CALIB", kCalibLarge, "c", 0);
#endif
}

void profile_start_fn(const char prefix[], const char name[], const char file[],
                      int line) {
  printf("%s %s:%d %s %s START\n", profile_global_prefix, file, line, prefix,
         name);
}

void profile_end_fn(const char prefix[], const char name[], const char file[],
                    int line) {
  printf("%s %s:%d %s %s END\n", profile_global_prefix, file, line, prefix,
         name);
}
