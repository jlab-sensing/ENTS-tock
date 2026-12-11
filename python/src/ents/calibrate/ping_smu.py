"""To test connection via socket to Kiethley 2450

Stephen Taylor, 5/20/2024
"""

import socket
import sys
import warnings

_DEPRECATION_MSG = (
    "ents.calibrate.ping_smu is deprecated; use ents.profile.smu and "
    "'ents profile --smu-host' instead."
)


def ping_smu(host, port):
    warnings.warn(_DEPRECATION_MSG, DeprecationWarning, stacklevel=2)
    print(f"Warning: {_DEPRECATION_MSG}", file=sys.stderr)
    # Create a TCP/IP socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    # Set a timeout for the connection attempt
    sock.settimeout(1)

    # Connect to the SMU
    sock.connect((host, port))

    # Send the *IDN? command
    sock.sendall(b"*RST\n")
    sock.sendall(b"*IDN?\n")

    # Receive the response
    response = sock.recv(1024)
    response = response.strip()
    print("Response from SMU:", response)

    # Close the socket
    sock.close()


if __name__ == "__main__":
    # Specify the IP address or hostname of the SMU and its port
    smu_host = (
        "128.114.204.56"  # Replace with the actual IP address or hostname of the SMU
    )
    smu_port = 23  # Replace with the actual port used by the SMU

    # Ping the SMU
    ping_smu(smu_host, smu_port)
