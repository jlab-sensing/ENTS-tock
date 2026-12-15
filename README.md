[![ci](https://github.com/jlab-sensing/ENTS-tock/actions/workflows/ci.yml/badge.svg)](https://github.com/jlab-sensing/ENTS-tock/actions/workflows/ci.yml)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/14066/badge)](https://www.bestpractices.dev/projects/14066)

# ENTS-tock

Userspace Implementation of ENTS on the tock operating system.


## Building

Any of the build shell script can be run with CI options with `CI=true` environment variable. For example the following will show formatting errors without automatically fixing them.

`CI=true ./format.sh`

## Specify ignore formatting

You can list files to be ignored by `clang-format` using `.clang-format-ignore`. This file is primarily used for files that were copied from another repository where you want to keep the original formatting. Example from `embedded/stm32/tests/` for the Unity test framework. The `clang-format` tool will search through parent directories so they can be placed anywhere in the diretory structure.

```
unity/*
```

## FAQ

The following means there is likely something wrong with the include paths to the nanopb library.

```
../../../libtock-c/../libents/src/libents/controller/modules/../../proto/user_config.pb.h:9:2: error: #error Regenerate this file with the current version of nanopb generator.
    9 | #error Regenerate this file with the current version of nanopb generator.
      |  ^~~~~
```


### Error when flashing

If you are seeing the following errors when flashing, tockloader should be downgraded to this specific version.

```
https://github.com/tyler-potyondy/tockloader/tree/ents-patch
```

Pip styling install link

```
git+https://github.com/tyler-potyondy/tockloader.git@ents-patch
```

Errors when flashing

```
...
Debug: 307 188 hla_target.c:417 adapter_halt(): adapter_halt
Debug: 308 188 hla_target.c:420 adapter_halt(): target was already halted
Debug: 309 188 command.c:155 script_debug(): command - dump_image /tmp/tmpiz5s396v.bin 0x8040000 200
Debug: 310 188 target.c:2475 target_read_buffer(): reading buffer of 200 byte at 0x08040000
Debug: 311 188 hla_target.c:601 adapter_read_memory(): adapter_read_memory 0x08040000 4 50
Debug: 312 188 stlink_usb.c:1100 stlink_usb_error_check(): STLINK_SWD_AP_FAULT
Debug: 313 188 command.c:544 run_command(): Command 'dump_image' failed with error code -4
User : 314 188 command.c:608 command_run_line(): 
Debug: 315 188 target.c:2199 target_free_all_working_areas_restore(): freeing all working areas
Debug: 316 189 hla_interface.c:119 hl_interface_quit(): hl_interface_quit
Debug: 317 189 stlink_usb.c:1659 stlink_usb_exit_mode(): MODE: 0x02

[ERROR  ] openocd error
make: *** [../../../libtock-c/Program.mk:27: install] Error 1
```
