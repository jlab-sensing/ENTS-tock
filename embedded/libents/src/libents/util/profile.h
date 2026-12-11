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
 * @file power.h
 */

#pragma once

#ifdef __cplusplus
extern "C" {
#endif

#include <stdio.h>

#ifndef PROFILE_ENABLE
#define PROFILE_ENABLE 1
#endif

/**
 * @ingroup util
 * @{
 */


/**
 * @brief Records the start of a task.
 *
 * @param prefix Profile category.
 * @param name Name of task.
 */
#if PROFILE_ENABLE
#define PROFILE_START(prefix, name) profile_start_fn(prefix, name, __FILE__, __LINE__);
#else
#define PROFILE_START(prefix, name) ((void) 0)
#endif

/**
 * @brief Records the end of task.
 * @copy details profile_start
 */
#if PROFILE_ENABLE
#define PROFILE_END(prefix, name) profile_end_fn(prefix, name, __FILE__, __LINE__);
#else
#define PROFILE_END(prefix, name) ((void) 0)
#endif

/**
 * @brief Calibrates time to print messages.
 *
 * Sends small (32 B), medium (64 B), and large (128 B) calibration message
 * pairs back to back so an external profiler can fit fixed and per-byte
 * serial printing overhead.
 */
void profile_init(void);

/**
 * @brief Function to record start of a task.
 *
 * @param prefix Profile category.
 * @param name Name of task.
 * @param file Source filename.
 * @param line Source line.
 */
void profile_start_fn(const char prefix[], const char name[], const char file[], int line);


/**
 * @brief Function to record end of a task.
 * @copydetails profile_start_fn
 */
void profile_end_fn(const char prefix[], const char name[], const char file[], int line);

/** @} */

#ifdef __cplusplus
}
#endif
