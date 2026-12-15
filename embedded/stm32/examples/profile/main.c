#include <libents/util/profile.h>
#include <libtock-sync/services/alarm.h>
#include <libtock/interface/led.h>
#include <stdio.h>
#include <ulog.h>

static void func_one(void) {
  PROFILE_START("one");

  libtock_led_on(0);

  PROFILE_END("one");
}

static void func_two(void) {
  PROFILE_START("two");
  PROFILE_START("twothree");

  libtock_led_off(0);

  PROFILE_END("two");
}

static void func_three(void) {
  PROFILE_START("three");

  ulog_info("Three happend");

  PROFILE_END("three");
  PROFILE_END("twothree");
}

int main(void) {
  profile_init("PWR");

  // Print using provided logging library
  ulog_info("Profile Example");

  func_one();
  func_two();
  func_three();

  return 0;
}
