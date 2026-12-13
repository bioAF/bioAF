"""The cluster configuration catalog: what each provider offers, and the shapes behind the names.

Pure metadata, so DB-free. GCP's choices are the ones the Components page has always offered; AWS
offers native EC2 identifiers with their real CPU and memory.
"""

from __future__ import annotations

import pytest

from app.services.cluster_catalog import catalog_for


GCP_PIPELINE = [
    ("n2-highmem-8", "8 vCPU / 64 GB RAM", "Small pipelines", False),
    ("n2-highmem-16", "16 vCPU / 128 GB RAM", "Standard pipelines", True),
    ("n2-highmem-32", "32 vCPU / 256 GB RAM", "Large or multi-sample pipelines", False),
]
GCP_INTERACTIVE = [
    ("e2-standard-4", "4 vCPU / 16 GB RAM", "Light analysis (high availability)", False),
    ("e2-standard-8", "8 vCPU / 32 GB RAM", "General-purpose analysis (high availability)", True),
    ("e2-highmem-8", "8 vCPU / 64 GB RAM", "Large datasets (high availability)", False),
    ("n2-standard-4", "4 vCPU / 16 GB RAM", "Light analysis", False),
    ("n2-standard-8", "8 vCPU / 32 GB RAM", "General-purpose analysis", False),
    ("n2-highmem-8", "8 vCPU / 64 GB RAM", "Large datasets", False),
    ("n2-highmem-16", "16 vCPU / 128 GB RAM", "Very large datasets", False),
    ("n2-standard-32", "32 vCPU / 128 GB RAM", "Compute-intensive analysis", False),
    ("n2-highmem-32", "32 vCPU / 256 GB RAM", "Extreme memory workloads", False),
]


def _rows(options):
    return [(o.value, o.label, o.description, o.recommended) for o in options]


# --- GCP: unchanged choices and defaults -------------------------------------------------------


def test_gcp_offers_the_existing_choices_unchanged():
    catalog = catalog_for("gcp")
    assert _rows(catalog.pipeline_machines) == GCP_PIPELINE
    assert _rows(catalog.interactive_machines) == GCP_INTERACTIVE
    assert [(d.value, d.label) for d in catalog.disk_types] == [
        ("pd-standard", "Standard (HDD) - cheapest, slowest"),
        ("pd-balanced", "Balanced (SSD) - ~2x cost, much faster"),
        ("pd-ssd", "SSD - fastest, highest cost"),
    ]
    assert catalog.disk_unit == "GB"


def test_gcp_defaults_are_the_existing_ones():
    d = catalog_for("gcp").defaults
    assert (d.pipeline_machine_type, d.pipeline_max_nodes, d.pipeline_use_spot) == ("n2-highmem-16", 20, True)
    assert (d.pipeline_disk_size_gb, d.pipeline_disk_type) == (100, "pd-standard")
    assert (d.interactive_machine_type, d.interactive_max_nodes) == ("e2-standard-8", 5)


@pytest.mark.parametrize(
    "name,shape",
    [
        ("n2-highmem-16", (16, 128)),
        ("e2-standard-8", (8, 32)),
        # Outside the dropdown but resolvable from GCE's naming, as before.
        ("n2-standard-32", (32, 128)),
        ("c2-highcpu-16", (16, 16)),
        ("n1-standard-8-nvidia-tesla-t4", (8, 30)),
    ],
)
def test_gcp_resolves_supported_custom_names_as_before(name, shape):
    resolved = catalog_for("gcp").shape(name)
    assert (resolved.cpu, resolved.memory_gb) == shape


def test_gcp_leaves_an_unreadable_name_unresolved():
    assert catalog_for("gcp").shape("custom-weird") is None


@pytest.mark.parametrize(
    "name,allocatable",
    [("n2-highmem-16", (14, 110)), ("e2-standard-8", (7, 27)), ("n2-standard-4", (3, 13))],
)
def test_gcp_allocatable_capacity_is_the_measured_table(name, allocatable):
    catalog = catalog_for("gcp")
    assert catalog.allocatable(catalog.shape(name)) == allocatable


def test_gcp_disk_allocatable_keeps_its_measured_ratio():
    assert catalog_for("gcp").disk_allocatable_gb(500) == 300
    assert catalog_for("gcp").disk_allocatable_gb(100) == 60


# --- AWS: native identifiers with real shapes ----------------------------------------------------


def test_aws_offers_native_ec2_choices_with_their_real_shapes():
    catalog = catalog_for("aws")
    assert [(o.value, o.cpu, o.memory_gb, o.recommended) for o in catalog.pipeline_machines] == [
        ("r5.2xlarge", 8, 64, False),
        ("r5.4xlarge", 16, 128, True),
        ("r5.8xlarge", 32, 256, False),
    ]
    interactive = [(o.value, o.cpu, o.memory_gb) for o in catalog.interactive_machines]
    assert interactive == [
        ("m5.xlarge", 4, 16),
        ("m5.2xlarge", 8, 32),
        ("r5.2xlarge", 8, 64),
        ("r5.4xlarge", 16, 128),
        ("m5.8xlarge", 32, 128),
        ("r5.8xlarge", 32, 256),
    ]
    assert [o.value for o in catalog.interactive_machines if o.recommended] == ["m5.2xlarge"]
    assert all(o.label == f"{o.cpu} vCPU / {o.memory_gb} GiB RAM" for o in catalog.interactive_machines)


def test_aws_offers_gp3_and_gp2_in_gib():
    catalog = catalog_for("aws")
    assert [d.value for d in catalog.disk_types] == ["gp3", "gp2"]
    assert catalog.disk_unit == "GiB"


def test_aws_defaults_are_the_compute_module_defaults_with_gp3_for_fresh_groups():
    d = catalog_for("aws").defaults
    assert (d.pipeline_machine_type, d.pipeline_max_nodes, d.pipeline_use_spot) == ("r5.4xlarge", 20, True)
    assert (d.pipeline_disk_size_gb, d.pipeline_disk_type) == (100, "gp3")
    assert (d.interactive_machine_type, d.interactive_max_nodes) == ("m5.2xlarge", 5)


@pytest.mark.parametrize(
    "name,shape",
    [
        ("r5.4xlarge", (16, 128)),
        ("m5.xlarge", (4, 16)),
        ("m6i.4xlarge", (16, 64)),
        ("r5b.2xlarge", (8, 64)),
        ("r6id.large", (2, 16)),
        ("c5.9xlarge", (36, 72)),
    ],
)
def test_aws_resolves_standard_ec2_names(name, shape):
    resolved = catalog_for("aws").shape(name)
    assert (resolved.cpu, resolved.memory_gb) == shape


@pytest.mark.parametrize(
    "name",
    [
        "m6g.large",  # Graviton (ARM): not supported for cluster pools
        "c7gn.xlarge",
        "g4dn.xlarge",  # GPU families
        "p3.2xlarge",
        "m7i-flex.large",  # variable shape
        "m5.metal",
        "t3.large",  # burstable: size names do not follow the standard ladder
        "n2-highmem-16",  # a GCE name is not an EC2 shape
        "",
    ],
)
def test_aws_does_not_resolve_unsupported_or_foreign_names(name):
    assert catalog_for("aws").shape(name) is None


@pytest.mark.parametrize(
    "gce,ec2",
    [
        ("n2-highmem-16", "r5.4xlarge"),
        ("n2-highmem-8", "r5.2xlarge"),
        ("e2-standard-8", "m5.2xlarge"),
        ("n2-standard-32", "m5.8xlarge"),
        ("n2-highmem-32", "r5.8xlarge"),
    ],
)
def test_aws_translates_historical_gce_names_with_an_explicit_shape_mapping(gce, ec2):
    assert catalog_for("aws").alias(gce) == ec2


@pytest.mark.parametrize("name", ["n1-standard-8-nvidia-tesla-t4", "n2-highmem-64", "custom-weird", "r5.4xlarge"])
def test_aws_has_no_alias_without_an_explicit_cpu_mapping(name):
    assert catalog_for("aws").alias(name) is None


def test_aws_allocatable_capacity_is_conservative_and_never_the_gce_fallback():
    catalog = catalog_for("aws")
    assert catalog.allocatable(catalog.shape("r5.4xlarge")) == (14, 110)
    assert catalog.allocatable(catalog.shape("m5.xlarge")) == (3, 13)
    assert catalog.allocatable(catalog.shape("r5.2xlarge")) == (7, 55)


def test_aws_disk_allocatable_follows_the_eks_kubelet_reservations():
    # EKS AMI kubelet defaults: nodefs.available<10% hard eviction plus 1 GiB kube-reserved storage.
    assert catalog_for("aws").disk_allocatable_gb(100) == 89
    assert catalog_for("aws").disk_allocatable_gb(500) == 449
