cwlVersion: v1.2
$namespaces:
  s: https://schema.org/
# Must equal the pyproject.toml version and the dockerPull tag. Change all three with `make bump VERSION=x.y.z`.
s:softwareVersion: 0.1.0
schemas:
  - http://schema.org/version/9.0/schemaorg-current-http.rdf

$graph:
  # The Workflow's id is the workflow ID on the Hub.
  - class: Workflow
    id: hex-stats
    label: Hexagon statistics from Sentinel-2 ARD
    doc: >-
      Per-hexagon statistics (mean, std, min, max, median) of Sentinel-2 ARD bands B02, B03, B04, B08 and NDVI
      for a hexagon grid. Searches the EODH sentinel2_ard collection between the start and end dates, picks the
      pass with the least cloud over the hexagons, and fills cloudy hexagons from passes up to 30 days away.
      Writes a GeoParquet table (one row per hexagon, with the source date and a quality flag), run metadata,
      and a mean-NDVI map.
    requirements:
      # The runner sizes the job's pods from the largest ResourceRequirement in the file.
      - class: ResourceRequirement
        coresMax: 2
        ramMax: 4096
    inputs:
      hex_url:
        label: Hexagon grid URL
        doc: >-
          HTTPS URL of the hexagon grid: a GeoPackage, GeoParquet or GeoJSON file in any CRS,
          for example a file under your workspace's public/ folder.
        type: string
      start_date:
        label: Start date
        doc: First date to search, YYYY-MM-DD.
        type: string
        default: "2025-05-01"
      end_date:
        label: End date
        doc: Last date to search, YYYY-MM-DD.
        type: string
        default: "2025-08-31"
      hex_id_col:
        label: Hexagon id column
        doc: Column in the grid that holds a unique id for each hexagon.
        type: string
        default: identifier
    outputs:
      - id: results
        type: Directory
        outputSource:
          - main/results
    steps:
      main:
        run: "#main-tool"
        in:
          hex_url: hex_url
          start_date: start_date
          end_date: end_date
          hex_id_col: hex_id_col
        out: [results]

  - class: CommandLineTool
    id: main-tool
    requirements:
      - class: ResourceRequirement
        coresMax: 2
        ramMax: 4096
      - class: NetworkAccess
        networkAccess: true
    hints:
      DockerRequirement:
        dockerPull: ghcr.io/agstephens/eodh-hex-stats:0.1.0
    baseCommand: ["python3", "/app/main.py"]
    inputs:
      hex_url:
        type: string
        inputBinding:
          prefix: --hex_url=
          separate: false
      start_date:
        type: string?
        inputBinding:
          prefix: --start_date=
          separate: false
      end_date:
        type: string?
        inputBinding:
          prefix: --end_date=
          separate: false
      hex_id_col:
        type: string?
        inputBinding:
          prefix: --hex_id_col=
          separate: false
    outputs:
      results:
        type: Directory
        outputBinding:
          glob: "."
