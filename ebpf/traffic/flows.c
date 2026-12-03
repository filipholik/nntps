// flows.c - XDP program: count packets and bytes per (receiving interface, protocol, destination host)
#include <linux/bpf.h>
#include <linux/if_ether.h>
#include <linux/ip.h>
#include <linux/in.h>
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_endian.h>

enum { P_OTHER = 0, P_ICMP = 1, P_TCP = 2, P_UDP = 3, P_ARP = 4 };

struct key {
    __u32 ifindex;   /* receiving interface */
    __u32 proto;     /* P_* class above */
    __u32 dst;       /* last byte of the destination MAC (Mininet host 00:00:00:00:00:NN), 0 = other */
};

struct stats {
    __u64 packets;
    __u64 bytes;
};

/* One copy of the counters per CPU: no locking needed, userspace sums them */
struct {
    __uint(type, BPF_MAP_TYPE_PERCPU_HASH);
    __uint(max_entries, 4096);
    __type(key, struct key);
    __type(value, struct stats);
} flow_stats SEC(".maps");

SEC("xdp")
int xdp_flows(struct xdp_md *ctx)
{
    void *data     = (void *)(long)ctx->data;
    void *data_end = (void *)(long)ctx->data_end;
    struct ethhdr *eth = data;

    if ((void *)(eth + 1) > data_end)               /* too short */
        return XDP_PASS;

    struct key k = { .ifindex = ctx->ingress_ifindex, .proto = P_OTHER, .dst = 0 };
    __u64 len = data_end - data;

    /* Mininet hosts have MACs 00:00:00:00:00:NN: remember NN of the destination */
    const unsigned char *d = eth->h_dest;
    if (!(d[0] | d[1] | d[2] | d[3] | d[4]))
        k.dst = d[5];

    /* classify: ARP and IPv4 (ICMP / TCP / UDP); everything else is "other" */
    __u16 type = bpf_ntohs(eth->h_proto);
    if (type == ETH_P_ARP) {
        k.proto = P_ARP;
    } else if (type == ETH_P_IP) {
        struct iphdr *ip = (void *)(eth + 1);
        if ((void *)(ip + 1) <= data_end) {         /* bounds check for the verifier */
            if (ip->protocol == IPPROTO_ICMP)
                k.proto = P_ICMP;
            else if (ip->protocol == IPPROTO_TCP)
                k.proto = P_TCP;
            else if (ip->protocol == IPPROTO_UDP)
                k.proto = P_UDP;
        }
    }

    struct stats *s = bpf_map_lookup_elem(&flow_stats, &k);
    if (s) {
        s->packets += 1;
        s->bytes += len;
    } else {
        struct stats init = { .packets = 1, .bytes = len };
        if (bpf_map_update_elem(&flow_stats, &k, &init, BPF_NOEXIST) < 0) {
            s = bpf_map_lookup_elem(&flow_stats, &k);   /* another CPU was faster */
            if (s) {
                s->packets += 1;
                s->bytes += len;
            }
        }
    }
    return XDP_PASS;                                /* observe only, never interfere */
}

char LICENSE[] SEC("license") = "GPL";
