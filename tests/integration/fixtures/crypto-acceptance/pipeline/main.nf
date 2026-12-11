// The S4 acceptance pipeline (dec-sec step 05): register as a Custom Pipeline on a published Environment Version.
// COPY copies the staged fixture; DIGEST writes its byte count and SHA-256, which must equal expected.json's
// pipeline_output for transfer-1mib.bin. No network access, no reference data.
nextflow.enable.dsl = 2

params.input = null
params.outdir = 'results'

process COPY {
    input:
    path fixture

    output:
    path 'copy.bin'

    script:
    """
    cp ${fixture} copy.bin
    """
}

process DIGEST {
    publishDir params.outdir, mode: 'copy'

    input:
    path copied

    output:
    path 'digest.txt'

    script:
    """
    printf '%s %s\\n' "\$(wc -c < ${copied} | tr -d ' ')" "\$(sha256sum ${copied} | cut -d' ' -f1)" > digest.txt
    """
}

workflow {
    if (!params.input) {
        error 'Set --input to the staged transfer-1mib.bin'
    }
    DIGEST(COPY(Channel.fromPath(params.input, checkIfExists: true)))
}
