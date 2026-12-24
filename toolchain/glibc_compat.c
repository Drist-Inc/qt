double driscord_hypot_glibc_2_2_5(double x, double y);
__asm__(".symver driscord_hypot_glibc_2_2_5, hypot@GLIBC_2.2.5");

double __wrap_hypot(double x, double y) { return driscord_hypot_glibc_2_2_5(x, y); }

float driscord_hypotf_glibc_2_2_5(float x, float y);
__asm__(".symver driscord_hypotf_glibc_2_2_5, hypotf@GLIBC_2.2.5");

float __wrap_hypotf(float x, float y) { return driscord_hypotf_glibc_2_2_5(x, y); }
