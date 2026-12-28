#
# spec file for the Orca Remote FreeRDP channel add-in
#
# SPDX-License-Identifier: GPL-2.0-or-later
#
Name:           orca-remote-freerdp
Version:        0.3.0
Release:        1
Summary:        FreeRDP add-in carrying rdAccess speech and braille to Orca Remote
License:        GPL-2.0-or-later
URL:            https://github.com/helmsaccess/orca-remote
Source0:        freerdp_dvc.c
Source1:        COPYING
BuildRequires:  freerdp-devel >= 3.0
BuildRequires:  gcc
BuildRequires:  pkgconfig(freerdp3)
BuildRequires:  pkgconfig(winpr3)
Requires:       freerdp >= 3.0

%description
Dynamic virtual channel add-in for FreeRDP 3 (xfreerdp /dvc:orca-remote).
It accepts the rdAccess channels NVDA-SPEECH and NVDA-BRAILLE and passes
them to the Orca Remote client process of the same user through private
Unix sockets. Without that process the channels are refused.

%prep
cp %{SOURCE0} %{SOURCE1} .

%build
gcc %{optflags} -std=c11 -Wall -Wextra -Werror -fPIC -shared \
    -Wl,-z,relro,-z,now,-z,defs -o liborca-remote-client.so freerdp_dvc.c \
    $(pkg-config --cflags --libs freerdp3 winpr3) -lpthread

%install
install -D -m 0755 liborca-remote-client.so %{buildroot}%{_libdir}/freerdp3/liborca-remote-client.so

%files
%license COPYING
%dir %{_libdir}/freerdp3
%{_libdir}/freerdp3/liborca-remote-client.so

%changelog
* Fri Dec 25 2026 Emanuel Helms <emanuel@helmsaccess.de> - 0.3.0-1
- Ship the license text; first release for a package repository
