#include <libtock-sync/services/alarm.h>
#include <stdio.h>
#include <ulog.h>
#include <libents/util/profile.h>
#include <libtock/interface/led.h>


void func_one(void) {
  PROFILE_START("PWR", "one");

  libtock_led_on(0);

  PROFILE_END("PWR", "one");
}


void func_two(void) {
  PROFILE_START("PWR", "two");
  PROFILE_START("TIME", "twothree");

  libtock_led_off(0);

  PROFILE_END("PWR", "two");
}

void func_three(void) {
  PROFILE_START("PWR", "three");

  ulog_info("Three happend");

  PROFILE_END("PWR", "three");
  PROFILE_END("TIME", "twothree");
}



int main(void) {
  profile_init();

  // Print using provided logging library
  ulog_info("Profile Example");

  func_one();
  func_two();
  func_three();

  return 0;
}
