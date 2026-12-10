#include "profile.h"

const char profile_global_prefix[] = "PROFILE";

void profile_start_fn(const char prefix[], const char name[], const char file[], int line) {
  printf("%s %s:%d %s %s START\n", profile_global_prefix, file, line, prefix, name);
}

void profile_end_fn(const char prefix[], const char name[], const char file[], int line) {
  printf("%s %s:%d %s %s END\n", profile_global_prefix, file, line, prefix, name);
}
