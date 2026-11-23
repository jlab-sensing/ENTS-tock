/**
 * @file wifi.h
 * @author John Madden (jmadden173@pm.me)
 * @brief Upload measurements over WiFi through the esp32
 *
 * Mirrors the interface in lorawan.h. All functions block until the esp32
 * responds and return a negative value on error.
 */

#pragma once

#include <stdint.h>

/**
 * @brief Connect to the WiFi network and check the API endpoint
 *
 * Uses the SSID, password, and API endpoint URL from the user config. The URL
 * must be set before uploading, as the esp32 posts to the URL from the most
 * recent API check.
 *
 * @return 0 on success, negative on error
 */
int wifi_init(void);

/**
 * @brief Set the system time from the esp32 NTP client
 *
 * @return 0 on success, negative on error
 */
int wifi_timesync(void);

/**
 * @brief Post a payload to the API endpoint
 *
 * @param buffer Encoded RepeatedSensorMeasurements
 * @param length Length of @p buffer
 *
 * @return 0 on success (HTTP 200), negative on error
 */
int wifi_upload(const uint8_t* buffer, int length);
