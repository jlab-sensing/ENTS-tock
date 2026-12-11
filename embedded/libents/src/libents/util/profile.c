#include "profile.h"

#include <stddef.h>
#include <stdio.h>

const char profile_global_prefix[] = "PROFILE";

enum { kProfileMsgBufferSize = 256, kProfilePrefixSize = 64 };

static const char kDefaultAppPrefix[] = "APP";
static char s_app_prefix[kProfilePrefixSize] = "APP";

#if PROFILE_ENABLE
static const char kCalibPrefix[] = "CALIB";
static const char kCalibSmall[] = "SMALL_032";
static const char kCalibMedium[] =
    "MEDIUM_064_XXXXXXXXXXXXXXXXXXXXXXXXXXXXXX";
static const char kCalibLarge[] =
    "LARGE_128_XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
    "XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX";
#endif

static void profile_default_output(const char* msg) { printf("%s", msg); }

static profile_output_fn_t s_profile_output_fn = profile_default_output;

void profile_set_output(profile_output_fn_t output_fn) {
  s_profile_output_fn =
      (output_fn != NULL) ? output_fn : profile_default_output;
}

static void profile_emit_event(const char prefix[], const char name[],
                               const char file[], int line,
                               const char event[]) {
  char buf[kProfileMsgBufferSize];
  int len = snprintf(buf, sizeof(buf), "%s %s:%d %s %s %s\n",
                     profile_global_prefix, file, line, prefix, name, event);
  if (len < 0) {
    return;
  }
  s_profile_output_fn(buf);
}

void profile_init(const char prefix[]) {
  if (prefix != NULL && prefix[0] != '\0') {
    snprintf(s_app_prefix, sizeof(s_app_prefix), "%s", prefix);
  } else {
    snprintf(s_app_prefix, sizeof(s_app_prefix), "%s", kDefaultAppPrefix);
  }

  profile_emit_event(kCalibPrefix, kCalibSmall, "c", 0, "START");
  profile_emit_event(kCalibPrefix, kCalibSmall, "c", 0, "END");

  profile_emit_event(kCalibPrefix, kCalibMedium, "c", 0, "START");
  profile_emit_event(kCalibPrefix, kCalibMedium, "c", 0, "END");

  profile_emit_event(kCalibPrefix, kCalibLarge, "c", 0, "START");
  profile_emit_event(kCalibPrefix, kCalibLarge, "c", 0, "END");
}

void profile_start_fn(const char name[], const char file[], int line) {
  profile_emit_event(s_app_prefix, name, file, line, "START");
}

void profile_end_fn(const char name[], const char file[], int line) {
  profile_emit_event(s_app_prefix, name, file, line, "END");
}
