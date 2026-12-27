"""Emit a host-only validator test. Pipe to a .cpp and run with assertions enabled."""
from pathlib import Path

source = (Path(__file__).resolve().parents[2] / 'calibration/k230d_id.c').read_text(encoding='utf-8')
begin = source.index('static int id_packet(')
print('#include <assert.h>\n#include <stdint.h>\n#include <stdio.h>')
print(source[begin:source.index('\n}', begin)+2])
print(r'''
static bool allowed(uint8_t *p, int n) {
    uint8_t sum = 0;
    for (int i = 2; i < n - 1; i++) sum += p[i];
    p[n-1] = ~sum;
    bool accepted = id_packet(p,n);
    p[n-1] ^= 1;
    assert(!id_packet(p,n));
    return accepted;
}
int main() {
    uint8_t p[24] = {255,255,1,4,3,5};
    unsigned long tests = 0;
    for (int sid=0; sid<256; ++sid) {
        p[2]=sid;
        for (int target=0; target<256; ++target) {
            p[6]=target;
            assert(allowed(p,8)==(sid<=253 && target<=253 && sid!=target));
            tests++;
        }
        for (int op=0; op<256; ++op) {
            p[4]=op; p[5]=40; p[6]=1;
            assert(allowed(p,8)==(sid<=253 && (op==2 || op==3)));
            tests++;
        }
        p[4]=3; p[5]=5;
    }
    p[2]=1;
    for(int n=8;n<=9;++n) {
        p[3]=n-4;
        for(int addr=0;addr<256;++addr) {
            p[5]=addr;
            for(int v=0;v<(n==8?256:65536);++v) {
                p[6]=v; p[7]=v>>8;
                bool ok=n==8 ? ((addr==5 && v<=253 && v!=1) ||
                                ((addr==40 || addr==55) && v<=1)) :
                               ((addr==42 && v<4096) || (addr==44 && v>=1 && v<=2047) ||
                                addr==46 || (addr==50 && v==5130));
                assert(allowed(p,n)==ok);
                tests++;
            }
        }
    }
    p[4]=2; p[3]=4;
    for(int a=0;a<256;++a) for(int n=0;n<256;++n) {
        p[5]=a; p[6]=n;
        bool ok = (n==1 && (a==5 || a==33 || a==40 || a==55)) ||
                  (n==4 && a==9) ||
                  (n==2 && (a==28 || a==42 || a==44 || a==46 || a==50 || a==56));
        assert(allowed(p,8)==ok);
        tests++;
    }
    printf("PASS %lu ID packet cases plus corrupted checksums\n",tests);
}
''')
