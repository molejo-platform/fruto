FROM postgres:17.6-bookworm@sha256:f3bd19c606e442c3d7bdfa8002e03fe260a1023351e0ea4598032022b68dd6e3

RUN usermod --uid 65532 postgres \
    && groupmod --gid 65532 postgres \
    && chown -R 65532:65532 /var/lib/postgresql /var/run/postgresql

COPY --chmod=755 entrypoint.sh /usr/local/bin/molejo-postgres-entrypoint
USER 65532:65532
ENTRYPOINT ["molejo-postgres-entrypoint"]
CMD ["postgres"]
