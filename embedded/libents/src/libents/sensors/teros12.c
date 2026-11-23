#include "teros12.h"

#include <stdlib.h>
#include <string.h>
#ifdef TEROS12_DEBUG
#include <stdio.h>
#endif  // TEROS12_DEBUG

#include <libtock-sync/peripherals/sdi12.h>
#include <libtock-sync/services/alarm.h>

#include "../proto/sensor.h"


enum {
  BUFFER_SIZE = 32
};


static Teros12Data teros12_data = {};


/**
 * @brief Parse measurement string from Teros21 sensor
 *
 * The buffer is expected to be the following format. [+-] can either be a + or
 * - sign.:
 * a+<calibratedCountsVWC>[+-]<temperature>+<electricalConductivity>
 *
 * Example real world values:
 * 0+1846.16+22.3+1
 *
 * @param buffer Raw measurement string
 * @param data Pointer to the data structure to store the measurement
 * @return SDI12Status
 */
int Teros12ParseMeasurement(const char *buffer);


/**
 * @brief Parses a string
 */
static double parse_double(const char* str) {
  // buffer for storing "integer string"
  char buffer[BUFFER_SIZE] = {};
 
  int decimal_points = 0;

  // Copy without .
  int j = 0;
  for (int i = 0; str[i] != '\0'; i++) {
    if (str[i] != '.') {
      buffer[j++] = str[i];
      // once decimal detected add until end
      if (decimal_points > 0) {
        decimal_points++;
      }
    } else {
      // decimal detected
      decimal_points++;
    }
  }

  // remove the decimal point itself
  decimal_points--;

  // make cstring
  buffer[j] = '\0';

  int num_int = atoi(buffer);
  double num_double = (double) num_int;
  // loop division takes less space than pow from math.h
  for (int i = 0; i < decimal_points; i++) {
    num_double /= 10.;
  }

  return num_double;
}


int Teros12ParseMeasurement(const char *buffer) {
  // skip the command echo, the response starts after '!'
  const char* p = strchr(buffer, '!');
  if (p == NULL) {
    return -1;
  }
  p++;

  // address
  if (*p == '\0') {
    return -1;
  }
  teros12_data.addr = *p++;

  // vwc, temperature, ec. Each value starts with its sign.
  char field[BUFFER_SIZE] = {};
  for (int v = 0; v < 3; v++) {
    if (*p != '+' && *p != '-') {
      return -1;
    }

    int n = 0;
    field[n++] = *p++;
    while (*p != '\0' && *p != '+' && *p != '-' && *p != '\r' &&
           *p != '\n') {
      if (n >= BUFFER_SIZE - 1) {
        return -1;
      }
      field[n++] = *p++;
    }
    field[n] = '\0';

    // sign only, no digits
    if (n < 2) {
      return -1;
    }

    if (v == 0) {
      teros12_data.vwc = parse_double(field);
    } else if (v == 1) {
      teros12_data.temp = parse_double(field);
    } else {
      teros12_data.ec = (unsigned int) atoi(field);
    }
  }

  return 0;
}


/**
 * @brief Skip the null bytes from the BREAK at the start of a response
 *
 * @param buffer Received response
 * @param len Length of buffer
 * @return Start of the command echo
 */
static char* skip_break(uint8_t* buffer, int len) {
  int i = 0;
  while (i < len - 1 && buffer[i] == '\0') {
    i++;
  }
  return (char*) buffer + i;
}


/**
 * @brief Parse the time in seconds from a measure (M!) response
 *
 * The response after the command echo is atttn, where ttt is the number of
 * seconds until the measurement is ready.
 *
 * @param buffer M! response including the command echo
 * @return Seconds until ready, -1 if the response is malformed
 */
static int parse_measure_time(const char* buffer) {
  const char* p = strchr(buffer, '!');
  if (p == NULL) {
    return -1;
  }
  // skip '!' and the address
  p += 2;

  int seconds = 0;
  for (int i = 0; i < 3; i++) {
    if (p[i] < '0' || p[i] > '9') {
      return -1;
    }
    seconds = (seconds * 10) + (p[i] - '0');
  }

  return seconds;
}


#ifdef TEROS12_DEBUG
/**
 * @brief Print a raw SDI-12 response as hex and escaped ascii
 *
 * @param label Command the response is for
 * @param buf Response buffer
 * @param len Length of buf
 */
static void dump_response(const char* label, const uint8_t* buf, int len) {
  printf("Teros12 %s (%d bytes) hex:", label, len);
  for (int i = 0; i < len; i++) {
    printf(" %02X", buf[i]);
  }
  printf("\r\nTeros12 %s ascii: \"", label);
  for (int i = 0; i < len; i++) {
    if (buf[i] == '\r') {
      printf("\\r");
    } else if (buf[i] == '\n') {
      printf("\\n");
    } else if (buf[i] >= 0x20 && buf[i] < 0x7F) {
      printf("%c", buf[i]);
    } else {
      printf(".");
    }
  }
  printf("\"\r\n");
  // flush so the dump is printed even if parsing crashes
  fflush(stdout);
}
#endif  // TEROS12_DEBUG


Teros12Data Teros12GetMeasurement(void) {
  return teros12_data;
}



int Teros12Measure(char addr) {
  int ret = 0;

  uint8_t buffer[BUFFER_SIZE] = {};

  //
  // Send measure command
  //
  // The kernel receives until '\n', so the response is the BREAK, command
  // echo and the response. One less than the buffer size is read to keep the
  // buffer null terminated.
  //
  // \00M!00013\r\n
  //

  uint8_t meas_cmd[] = "0M!";
  meas_cmd[0] = (uint8_t) addr;

  ret = libtocksync_sdi12_write_and_receive(meas_cmd, 3, buffer,
                                            BUFFER_SIZE - 1);
  if (ret != RETURNCODE_SUCCESS) {
    return -1;
  }

  // clear parity bit
  for (int i = 0; i < BUFFER_SIZE; i++) {
    buffer[i] &= 0x7F;
  }

#ifdef TEROS12_DEBUG
  dump_response("M!", buffer, BUFFER_SIZE);
#endif  // TEROS12_DEBUG

  //
  // Wait for the measurement
  //
  // The sensor sends a service request ("a\r\n") when the measurement is
  // ready. It is not read as a missing or corrupted service request would
  // hang. Data can be requested once the time in the response has elapsed.
  //

  int seconds = parse_measure_time(skip_break(buffer, BUFFER_SIZE));
  if (seconds < 0) {
    return -1;
  }
  libtocksync_alarm_delay_ms((uint32_t) seconds * 1000);

  //
  // Read measurement data
  //
  // \00D0!0+1837.02+19.1+0\r\n
  //

  uint8_t read_cmd[] = "0D0!";
  read_cmd[0] = (uint8_t) addr;

  memset(buffer, 0, BUFFER_SIZE);
  ret = libtocksync_sdi12_write_and_receive(read_cmd, 4, buffer,
                                            BUFFER_SIZE - 1);
  if (ret != RETURNCODE_SUCCESS) {
    return -1;
  }

  // clear parity bit
  for (int i = 0; i < BUFFER_SIZE; i++) {
    buffer[i] &= 0x7F;
  }

#ifdef TEROS12_DEBUG
  dump_response("D0!", buffer, BUFFER_SIZE);
#endif  // TEROS12_DEBUG

  // parse measurement into data structure
  ret = Teros12ParseMeasurement(skip_break(buffer, BUFFER_SIZE));

  return ret;
}


uint8_t Teros12MeasureVWC(uint8_t* data, Metadata meta, uint32_t idx) {
  (void) idx;

  size_t data_len = 0;

  // calibration equation for mineral soils from Teros12 user manual and scale
  // to percent scale
  // https://publications.metergroup.com/Manuals/20587_TEROS11-12_Manual_Web.pdf?_gl=1*174xdyp*_gcl_au*MTIxODkwMzcuMTc0MTIwMjU3Nw..
  double vwc_adj = (3.879e-4 * teros12_data.vwc) - 0.6956;
  vwc_adj *= 100.;

  SensorStatus status = SENSOR_OK;
  status = EncodeDoubleMeasurement(meta, vwc_adj, SensorType_TEROS12_VWC_ADJ, data, &data_len);
  if (status != SENSOR_OK) {
    return -1;
  }

  return data_len;
}


uint8_t Teros12MeasureVWCRaw(uint8_t* data, Metadata meta, uint32_t idx) {
  (void) idx;
  
  size_t data_len = 0;

  SensorStatus status = SENSOR_OK;
  status = EncodeDoubleMeasurement(meta, teros12_data.vwc, SensorType_TEROS12_VWC, data, &data_len);
  if (status != SENSOR_OK) {
    return -1;
  }

  return data_len;
}

uint8_t Teros12MeasureTemp(uint8_t* data, Metadata meta, uint32_t idx) {
  (void) idx;
  
  size_t data_len = 0;

  SensorStatus status = SENSOR_OK;
  status = EncodeDoubleMeasurement(meta, teros12_data.temp, SensorType_TEROS12_TEMP, data, &data_len);
  if (status != SENSOR_OK) {
    return -1;
  }

  return data_len;
}


uint8_t Teros12MeasureEC(uint8_t* data, Metadata meta, uint32_t idx) {
  (void) idx;
  
  size_t data_len = 0;

  SensorStatus status = SENSOR_OK;
  status = EncodeDoubleMeasurement(meta, teros12_data.ec, SensorType_TEROS12_EC, data, &data_len);
  if (status != SENSOR_OK) {
    return -1;
  }

  return data_len;
}
