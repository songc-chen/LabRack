/*
 * labrack_allocate.c — Short-lived native Slurm 23.11 resource allocation helper.
 *
 * Calls slurm_allocate_resources() as the mapped local Linux user with:
 *   - immediate = 0 (supports queued detached allocations without a waiting client)
 *   - alloc_resp_port = 0 and other_port = 0 (no callback listener)
 *   - non-null work_dir (required by Slurm 23.11.10; errno 2063 otherwise)
 *   - optional --hold (desc.priority = 0 / JobHeldUser for post-approval scontrol update)
 *
 * Build against pinned Slurm 23.11.10 headers and runtime:
 *   gcc -O2 -Wall -Wextra -I/usr/include scripts/labrack_allocate.c -lslurm -o /usr/local/bin/labrack-allocate
 *
 * Validate version before activation:
 *   labrack-allocate --version
 */

#include <errno.h>
#include <getopt.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <slurm/slurm.h>
#include <slurm/slurm_errno.h>

static void print_usage(const char *prog) {
    fprintf(stderr,
            "Usage: %s [--version] --job-name NAME --comment TAG --partition PART "
            "--qos QOS --time MINUTES --work-dir DIR [--gpus N] [--cpus N] "
            "[--mem-mb MB] [--begin EPOCH] [--hold]\n",
            prog);
}

static int parse_u32(const char *raw, uint32_t *out) {
    char *end = NULL;
    unsigned long val;
    if (!raw || *raw == '\0' || *raw == '-') {
        return -1;
    }
    errno = 0;
    val = strtoul(raw, &end, 10);
    if (errno != 0 || !end || *end != '\0' || val > UINT32_MAX) {
        return -1;
    }
    *out = (uint32_t)val;
    return 0;
}

static int parse_u64(const char *raw, uint64_t *out) {
    char *end = NULL;
    unsigned long long val;
    if (!raw || *raw == '\0' || *raw == '-') {
        return -1;
    }
    errno = 0;
    val = strtoull(raw, &end, 10);
    if (errno != 0 || !end || *end != '\0') {
        return -1;
    }
    *out = (uint64_t)val;
    return 0;
}

int main(int argc, char **argv) {
    const char *job_name = NULL;
    const char *comment = NULL;
    const char *partition = NULL;
    const char *qos = NULL;
    const char *work_dir = NULL;
    uint32_t time_minutes = 0;
    uint32_t gpu_count = 0;
    uint32_t cpus = 0;
    uint64_t mem_mb = 0;
    uint64_t begin_epoch = 0;
    int hold = 0;
    int show_version = 0;

    static const struct option long_opts[] = {
        {"version", no_argument, NULL, 'V'},
        {"job-name", required_argument, NULL, 'J'},
        {"comment", required_argument, NULL, 'k'},
        {"partition", required_argument, NULL, 'p'},
        {"qos", required_argument, NULL, 'q'},
        {"time", required_argument, NULL, 't'},
        {"work-dir", required_argument, NULL, 'D'},
        {"gpus", required_argument, NULL, 'G'},
        {"cpus", required_argument, NULL, 'c'},
        {"mem-mb", required_argument, NULL, 'm'},
        {"begin", required_argument, NULL, 'b'},
        {"hold", no_argument, NULL, 'H'},
        {"help", no_argument, NULL, 'h'},
        {NULL, 0, NULL, 0},
    };

    int opt;
    while ((opt = getopt_long(argc, argv, "VJ:k:p:q:t:D:G:c:m:b:Hh", long_opts, NULL)) != -1) {
        switch (opt) {
            case 'V':
                show_version = 1;
                break;
            case 'J':
                job_name = optarg;
                break;
            case 'k':
                comment = optarg;
                break;
            case 'p':
                partition = optarg;
                break;
            case 'q':
                qos = optarg;
                break;
            case 't':
                if (parse_u32(optarg, &time_minutes) != 0 || time_minutes == 0) {
                    fprintf(stderr, "labrack-allocate: invalid --time '%s'\n", optarg);
                    return 2;
                }
                break;
            case 'D':
                work_dir = optarg;
                break;
            case 'G':
                if (parse_u32(optarg, &gpu_count) != 0) {
                    fprintf(stderr, "labrack-allocate: invalid --gpus '%s'\n", optarg);
                    return 2;
                }
                break;
            case 'c':
                if (parse_u32(optarg, &cpus) != 0 || cpus == 0 || cpus > UINT16_MAX) {
                    fprintf(stderr, "labrack-allocate: invalid --cpus '%s'\n", optarg);
                    return 2;
                }
                break;
            case 'm':
                if (parse_u64(optarg, &mem_mb) != 0 || mem_mb == 0) {
                    fprintf(stderr, "labrack-allocate: invalid --mem-mb '%s'\n", optarg);
                    return 2;
                }
                break;
            case 'b':
                if (parse_u64(optarg, &begin_epoch) != 0) {
                    fprintf(stderr, "labrack-allocate: invalid --begin '%s'\n", optarg);
                    return 2;
                }
                break;
            case 'H':
                hold = 1;
                break;
            case 'h':
                print_usage(argv[0]);
                return 0;
            default:
                print_usage(argv[0]);
                return 2;
        }
    }

    if (show_version) {
        long api_ver = slurm_api_version();
        printf("labrack-allocate compiled=%s runtime=%ld.%ld.%ld\n",
               SLURM_VERSION_STRING,
               SLURM_VERSION_MAJOR(api_ver),
               SLURM_VERSION_MINOR(api_ver),
               SLURM_VERSION_MICRO(api_ver));
        return 0;
    }

    if (!job_name || *job_name == '\0'
            || !comment || *comment == '\0'
            || !partition || *partition == '\0'
            || !qos || *qos == '\0'
            || !work_dir || *work_dir == '\0'
            || time_minutes == 0) {
        fprintf(stderr, "labrack-allocate: missing required options\n");
        print_usage(argv[0]);
        return 2;
    }

    if (geteuid() == 0) {
        fprintf(stderr, "labrack-allocate: refusing to run as root; invoke as mapped owner\n");
        return 2;
    }

    slurm_init(NULL);

    job_desc_msg_t desc;
    slurm_init_job_desc_msg(&desc);

    char tres_buf[64];
    desc.name = (char *)job_name;
    desc.comment = (char *)comment;
    desc.partition = (char *)partition;
    desc.qos = (char *)qos;
    desc.work_dir = (char *)work_dir;
    desc.user_id = getuid();
    desc.group_id = getgid();
    desc.time_limit = time_minutes;
    desc.min_nodes = 1;
    desc.max_nodes = 1;
    if (cpus > 0) {
        desc.min_cpus = cpus;
        desc.cpus_per_task = (uint16_t)cpus;
    }
    if (gpu_count > 0) {
        snprintf(tres_buf, sizeof(tres_buf), "gres/gpu:%u", gpu_count);
        desc.tres_per_node = tres_buf;
    }
    if (mem_mb > 0) {
        desc.pn_min_memory = mem_mb;
    }
    if (begin_epoch > 0) {
        desc.begin_time = (time_t)begin_epoch;
    }
    if (hold) {
        desc.priority = 0; /* JobHeldUser; promoted via admin scontrol update + release */
    }

    /* Detached allocation contract: no immediate fail, no callback listener. */
    desc.immediate = 0;
    desc.alloc_resp_port = 0;
    desc.other_port = 0;
    desc.wait_all_nodes = 0;

    resource_allocation_response_msg_t *resp = NULL;
    int rc = slurm_allocate_resources(&desc, &resp);
    if (rc != SLURM_SUCCESS || !resp) {
        int err = slurm_get_errno();
        fprintf(stderr, "labrack-allocate: error: %s\n", slurm_strerror(err));
        return 1;
    }

    printf("%u\n", resp->job_id);
    slurm_free_resource_allocation_response_msg(resp);
    return 0;
}
