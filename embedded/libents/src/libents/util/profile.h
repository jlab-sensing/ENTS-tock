/**
 * @brief Library for task execution for power profiling.
 *
 * A profile can be defined by a prefix and a name. The prefix defines
 * a group of tasks you want to profile. For example PWR for power profiling.
 * The name is for individual tasks such as measure, transmit, etc.
 *
 * An external script can parse the output to profile various aspects of the
 * system. The format is similar to microlog.
 *
 * @code{.txt}
 * PROFILE main.c:9 PWR one START
 * |         |        |   |   |
 * |         |        |   |   +- Event boundary (START or END)
 * |         |        |   +- Task identifier name
 * |         |        +- Subsystem or category prefix
 * |         +- Source file and line number where called
 * +- Fixed log record prefix
 * @endcode
 *
 * @date 2026-12-10
 * @author John Madden
 * @file profile.h
 */

#pragma once

#ifdef __cplusplus
extern "C" {
#endif

#ifndef PROFILE_ENABLE
#define PROFILE_ENABLE 1
#endif

/**
 * @ingroup util
 * @{
 */


#if PROFILE_ENABLE
#define PROFILE_INIT(name) profile_init(name)
#else
#define PROFILE_INIT(name) ((void) 0)
#endif

/**
 * @brief Records the start of a task using the global app prefix.
 *
 * @param name Name of task.
 */
#if PROFILE_ENABLE
#define PROFILE_START(name) profile_start_fn(name, __FILE__, __LINE__);
#else
#define PROFILE_START(name) ((void) 0)
#endif

/**
 * @brief Records the end of a task using the global app prefix.
 * @copydetails PROFILE_START
 */
#if PROFILE_ENABLE
#define PROFILE_END(name) profile_end_fn(name, __FILE__, __LINE__);
#else
#define PROFILE_END(name) ((void) 0)
#endif

/**
 * @brief Callback signature for emitting formatted profile messages.
 *
 * @param msg Null-terminated formatted profile line (including trailing newline).
 */
typedef void (*profile_output_fn_t)(const char* msg);

/**
 * @brief Overrides the output function used by the profiler.
 *
 * By default, profiler messages are written with `printf("%s", msg)`. Pass a
 * custom callback to route formatted messages to another transport (for
 * example, `Serial.print` on Arduino/ESP32), or pass `NULL` to restore the
 * default `printf` output.
 *
 * @param output_fn Callback invoked with each formatted profile message, or
 * `NULL` to restore default `printf` output.
 */
void profile_set_output(profile_output_fn_t output_fn);

/**
 * @brief Configures the global application prefix and calibrates print overhead.
 *
 * Sets the prefix used for all subsequent `PROFILE_START` and `PROFILE_END`
 * events and, when `PROFILE_ENABLE` is non-zero, sends small (32 B), medium
 * (64 B), and large (128 B) calibration message pairs back to back so an
 * external profiler can fit fixed and per-byte serial printing overhead.
 *
 * @param prefix Global prefix for the application (e.g. `"ESP32"`,
 * `"STM32_CORE"`). If `NULL` or empty, `"APP"` is used.
 */
void profile_init(const char prefix[]);

/**
 * @brief Function to record start of a task.
 *
 * @param name Name of task.
 * @param file Source filename.
 * @param line Source line.
 */
void profile_start_fn(const char name[], const char file[], int line);

/**
 * @brief Function to record end of a task.
 * @copydetails profile_start_fn
 */
void profile_end_fn(const char name[], const char file[], int line);

/** @} */

#ifdef __cplusplus
}
#endif
